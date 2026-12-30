#ifndef NOMINMAX
#define NOMINMAX
#endif
#include "rtx_engine.h"
#include "fsr_backend.h"
#include "xess_upscaler.h"

#include <windows.h>
#include <d3d12.h>
#include <dxgi1_6.h>
#include <wrl/client.h>

#ifdef REATOON_HAS_DLSS
#include "nvsdk_ngx.h"
#include "nvsdk_ngx_defs.h"
#include "nvsdk_ngx_helpers.h"
#include "nvsdk_ngx_defs_dlssd.h"
#include "nvsdk_ngx_helpers_dlssd_d3d.h"
#endif

#include <algorithm>
#include <array>
#include <atomic>
#include <cctype>
#include <chrono>
#include <cmath>
#include <cstring>
#include <fstream>
#include <functional>
#include <immintrin.h>
#include <intrin.h>
#include <limits>
#include <mutex>
#include <sstream>
#include <thread>
#include <type_traits>

using Microsoft::WRL::ComPtr;

namespace reatoon_rtx {
// Opt-in GPU measurements. Rows are dispatch iterations (not BSDF depth).
static std::atomic<bool> waveTiming{true};
static std::atomic<unsigned> groupMask{3};
static std::atomic<bool> uniformVolumeEnabled{true};
static std::atomic<bool> uniformVolumeActive{false};
extern "C" __declspec(dllexport) void rp_toon_uniform_volume(unsigned enabled) {
    uniformVolumeEnabled.store(enabled!=0);
}
extern "C" __declspec(dllexport) unsigned rp_toon_uniform_volume_active() {
    return uniformVolumeActive.load() ? 1u : 0u;
}
extern "C" __declspec(dllexport) void rp_toon_wave_grouping(unsigned flags) {
    groupMask.store(flags & 7u);
}
static std::atomic<unsigned> waveGpuNs[25][10]{};
extern "C" __declspec(dllexport) void rp_toon_wave_timing(unsigned enabled) {
    waveTiming.store(enabled!=0);
}
extern "C" __declspec(dllexport) unsigned rp_toon_wave_ns(unsigned stage,unsigned row) {
    return stage<10 && row<25 ? waveGpuNs[row][stage].load() : 0;
}
static std::atomic<unsigned> waveQueueCounts[3]{};
extern "C" __declspec(dllexport) unsigned rp_toon_wave_queue_count(unsigned q) {
    return q<3 ? waveQueueCounts[q].load():0;
}
static std::atomic<unsigned> waveStats{0}, waveReuse{0}, waveSamples{0}, wavePasses{0};
extern "C" __declspec(dllexport) unsigned rp_toon_wave_samples() {return waveSamples.load();}
extern "C" __declspec(dllexport) unsigned rp_toon_wave_passes() {return wavePasses.load();}
// Diagnostic only: counts of reused direct/indirect samples in a short
// strip of the previous frame. Requires REATOON_WAVE_PROBE at startup.
extern "C" __declspec(dllexport) unsigned rp_toon_wave_reuse() {return waveReuse.load();}
extern "C" __declspec(dllexport) unsigned rp_toon_wave_status() {return waveStats.load();}

namespace {

constexpr uint32_t kMaxBindlessTextures = 2048;
constexpr uint32_t kMaxLights = 256;
constexpr uint32_t kMaxLightLinkObjs = 32768;
constexpr uint32_t kMaxToonData = 4096;
constexpr uint32_t kLightLinkWordsPerObj = kMaxLights / 32u; // 8 uint32s = 256 bits per object
constexpr uint32_t kMaxLightBlockers = 64;
constexpr uint32_t kMaxProjLayers = 512;
// Descriptor layout inside shader-visible CBV/SRV/UAV heap:
//   [0]  SRV: TLAS (t0)
//   [1]  SRV: gVertices (t1)
//   [2]  SRV: gIndices (t2)
//   [3]  SRV: gTriMat (t3)
//   [4]  SRV: gMaterials (t4)
//   [5]  SRV: gLights (t5)
//   [6]  SRV: gSkyEnv (t6)
//   [7]  SRV: gSkyMarginalCDF (t7)
//   [8]  SRV: gSkyConditionalCDF (t8)
//   [9]  UAV: gAccumColor (u0) - diffuse + indirect + emission
//   [10] UAV: gAlbedoOut (u1)  - rgb=albedo, a=roughness
//   [11] UAV: gNormalDepthOut (u2)
//   [12] UAV: gNdcDepthOut (u3)
//   [13] UAV: gAccumSpec (u4)  - primary glossy specular + coat
//   [14] SRV: gAccumColor (for denoise pass 0)
//   [15] SRV: gAlbedoOut
//   [16] SRV: gNormalDepthOut
//   [17] SRV: gAccumSpec
//   [18] SRV: gDenoisePing
//   [19] UAV: gDenoisePing
//   [20] SRV: gDenoisePong
//   [21] UAV: gDenoisePong
//   [32 .. 32+kMaxBindlessTextures-1] SRVs: gTextures[] (t0, space1)
constexpr uint32_t kDescTlas = 0;
constexpr uint32_t kDescVertices = 1;
constexpr uint32_t kDescIndices = 2;
constexpr uint32_t kDescTriMat = 3;
constexpr uint32_t kDescMaterials = 4;
constexpr uint32_t kDescLights = 5;
constexpr uint32_t kDescSkyEnv = 6;
constexpr uint32_t kDescSkyMarg = 7;
constexpr uint32_t kDescSkyCond = 8;
constexpr uint32_t kDescUavAccum = 9;
constexpr uint32_t kDescUavAlbedo = 10;
constexpr uint32_t kDescUavNormDepth = 11;
constexpr uint32_t kDescUavNdcDepth = 12;
constexpr uint32_t kDescUavAccumSpec = 13;
constexpr uint32_t kDescUavMotionVec = 14;
constexpr uint32_t kDescUavRrDiffAlbedo = 15;
constexpr uint32_t kDescUavRrSpecAlbedo = 16;
constexpr uint32_t kDescUavRrNormRough = 17;
constexpr uint32_t kDescUavRrSpecHitDist = 18;
constexpr uint32_t kDescUavAccumVolFog = 19;
constexpr uint32_t kDescUavCompDepth = 20;
constexpr uint32_t kDescSrvAccum = 21;
constexpr uint32_t kDescSrvAlbedo = 22;
constexpr uint32_t kDescSrvNormDepth = 23;
constexpr uint32_t kDescSrvAccumSpec = 24;
constexpr uint32_t kDescSrvPing = 25;
constexpr uint32_t kDescUavPing = 26;
constexpr uint32_t kDescSrvPong = 27;
constexpr uint32_t kDescUavPong = 28;
constexpr uint32_t kDescSrvSpecPing = 29;
constexpr uint32_t kDescUavSpecPing = 30;
constexpr uint32_t kDescSrvSpecPong = 31;
constexpr uint32_t kDescUavSpecPong = 32;
constexpr uint32_t kDescSrvAccumVolFog = 33;
constexpr uint32_t kDescSrvVolPing = 34;
constexpr uint32_t kDescUavVolPing = 35;
constexpr uint32_t kDescSrvVolPong = 36;
constexpr uint32_t kDescUavVolPong = 37;
constexpr uint32_t kDescLightLinkMasks = 38;
constexpr uint32_t kDescLightBlockers = 39;
constexpr uint32_t kDescProjLayers = 40;
constexpr uint32_t kDescInstanceFirstTri = 41;
constexpr uint32_t kDescToonData = 42;
constexpr uint32_t kDescMeshLightTris = 43;
constexpr uint32_t kDescUdimSets = 44;
constexpr uint32_t kDescUdimTileMap = 45;
constexpr uint32_t kDescPrevDynVertices = 46;
constexpr uint32_t kDescPrevInstanceWorld = 47;
constexpr uint32_t kDescSrvOslBaseLit = 48;
constexpr uint32_t kDescSrvOslNormRough = 49;
constexpr uint32_t kDescSrvOslEmitMetal = 50;
constexpr uint32_t kDescSrvMotionVec = 51;
constexpr uint32_t kDescSrvVolHistory = 52;
constexpr uint32_t kDescSrvPrevNormDepth = 53;
constexpr uint32_t kDescOslInstrs = 56;
constexpr uint32_t kDescOslConsts = 57;
constexpr uint32_t kDescOslParams = 58;
constexpr uint32_t kDescOslProbes = 59;
constexpr uint32_t kDescOslStages = 60;
constexpr uint32_t kDescOslBindings = 61;
constexpr uint32_t kDescObjInvWorld = 62;
constexpr uint32_t kDescObjToWorld = 63;
constexpr uint32_t kDescOslUavBaseLit = 64;
constexpr uint32_t kDescOslUavNormRough = 65;
constexpr uint32_t kDescOslUavEmitMetal = 66;
constexpr uint32_t kDescVertexPages = 67;
constexpr uint32_t kDescBindlessBase = 72;
static_assert(kDescVertexPages + kVertexPageCount <= kDescBindlessBase);
static_assert(uint64_t(kVertexPageSize) * sizeof(RtxVertex) < (1ull << 31));
constexpr uint32_t kDescHeapSize = kDescBindlessBase + kMaxBindlessTextures;

struct alignas(256) FrameCBData {
    float invViewProj[16];
    float viewProj[16];
    float skyInvRot[16];
    float camPos[3];
    uint32_t width;
    float skyColorTint[3];
    uint32_t height;
    uint32_t sampleIndex;
    uint32_t sppThisFrame;
    uint32_t maxBounces;
    uint32_t lightCount;
    uint32_t skyWidth;
    uint32_t skyHeight;
    float skyIntensity;
    float skyTotalFlux;
    float skyDiffScale;
    float skySpecScale;
    uint32_t skyCameraVis;
    uint32_t onlyArnoldPrimary;
    float indirectClamp;
    uint32_t maxDiffDepth;
    uint32_t maxSpecDepth;
    uint32_t useDlss;
    float prevViewProj[16];
    float jitterOffset[2];
    uint32_t maxTransDepth;
    uint32_t maxVolumeDepth;
    // Real-time Atmospheric Volumetric Fog
    uint32_t volFogMode;
    float volFogDensity;
    float volFogAniso;
    float volFogAtten;
    float volFogColor[3];
    float volFogMaxDist;
    float volFogAttenColor[3];
    float volFogHeight;
    float volFogGroundPt[3];
    float volFogAffectCam;
    float volFogGroundN[3];
    uint32_t volFogSamples;
    float skyVolumeScale;
    uint32_t lightLinkObjCount;
    uint32_t lightBlockerCount;
    uint32_t sceneFlags; // bit0=hasNonOpaqueOrTransmissive, bit1=inInteraction
    // Physical Thin-Lens Camera Depth of Field
    float camRight[3];
    float dofApertureRadius;
    float camUp[3];
    float dofFocusDist;
    float camFwd[3];
    uint32_t dofBlades;
    float dofRotationRad;
    float dofCurvature;
    float dofAspectRatio;
    float camNear;
    // Unified DX12 aiToon / Lambert / surfaceShader lighting parameters
    uint32_t toonLightCount;
    uint32_t toonEnergyConserving;
    float toonShadowDensity;
    uint32_t toonCastShadows;
    float toonLightDirFlags[4][4];
    float toonLightColorLum[4][4];
    // Spatiotemporal seed + exact per-vertex & per-instance motion-vector layout
    uint32_t temporalSeed;
    uint32_t dynVertStart;
    uint32_t overlayVertStart;
    uint32_t prevInstCount;
    // Exact FP64-derived Reversed-Z (1=near, 0=far) projection coefficients + camera-relative ray origin
    float revDepthViewCol2[4];
    float revDepthProjCoeffs[4];
    uint32_t hasRevDepthCoeffs;
    float camRayOrigin[3];
    uint32_t displayWidth;
    uint32_t displayHeight;
};

inline float haltonSeq(uint32_t index, uint32_t base) {
    float f = 1.0f;
    float r = 0.0f;
    while (index > 0u) {
        f /= static_cast<float>(base);
        r += f * static_cast<float>(index % base);
        index /= base;
    }
    return r;
}

struct alignas(256) DenoiseCBData {
    uint32_t width;
    uint32_t height;
    uint32_t stepSize;
    uint32_t sampleCount;
    uint32_t passIndex;
    uint32_t totalPasses;
    float phiColor;
    float phiNormal;
    float temporalAlpha;
    uint32_t temporalFlags; // bit0=hasPrevHistory
    uint32_t pad0;
    uint32_t pad1;
};

inline uint64_t alignUp(uint64_t val, uint64_t alignment) {
    return (val + alignment - 1) & ~(alignment - 1);
}

inline uint16_t floatToHalfRtx(float f) {
    if (f > 65000.0f) f = 65000.0f;
    else if (f < -65000.0f) f = -65000.0f;
    uint32_t x;
    std::memcpy(&x, &f, sizeof(x));
    uint32_t sign = (x >> 16) & 0x8000u;
    int32_t exp = static_cast<int32_t>((x >> 23) & 0xFFu) - 127 + 15;
    uint32_t mant = x & 0x007FFFFFu;
    if (exp <= 0) {
        if (exp < -10) return static_cast<uint16_t>(sign);
        mant |= 0x00800000u;
        uint32_t shift = static_cast<uint32_t>(14 - exp);
        return static_cast<uint16_t>(sign | (mant >> shift));
    }
    if (exp >= 31) return static_cast<uint16_t>(sign | 0x7C00u);
    return static_cast<uint16_t>(sign | (static_cast<uint32_t>(exp) << 10) | (mant >> 13));
}

inline bool hasF16cRtx() {
    static const bool supported = []() {
        int regs[4] = {};
        __cpuid(regs, 1);
        return (regs[2] & (1 << 29)) != 0; // CPUID.01H:ECX.F16C[bit 29]
    }();
    return supported;
}

inline void convertFloatRowToHalfRtx(const float* src, uint16_t* dst, size_t count) {
    size_t k = 0;
    if (hasF16cRtx()) {
        const __m128 vMin = _mm_set1_ps(-65000.0f);
        const __m128 vMax = _mm_set1_ps(65000.0f);
        for (; k + 4 <= count; k += 4) {
            __m128 v = _mm_loadu_ps(src + k);
            v = _mm_min_ps(_mm_max_ps(v, vMin), vMax);
            __m128i h = _mm_cvtps_ph(v, _MM_FROUND_TO_NEAREST_INT);
            _mm_storel_epi64(reinterpret_cast<__m128i*>(dst + k), h);
        }
    }
    for (; k < count; ++k) {
        dst[k] = floatToHalfRtx(src[k]);
    }
}

bool readBinaryFile(const std::string& path, std::vector<uint8_t>& out) {
    std::ifstream ifs;
    int wlen = MultiByteToWideChar(CP_UTF8, 0, path.c_str(), -1, nullptr, 0);
    if (wlen > 1) {
        std::wstring wpath(static_cast<size_t>(wlen), L'\0');
        MultiByteToWideChar(CP_UTF8, 0, path.c_str(), -1, &wpath[0], wlen);
        ifs.open(wpath, std::ios::binary | std::ios::ate);
    }
    if (!ifs.is_open()) {
        ifs.open(path, std::ios::binary | std::ios::ate);
    }
    if (!ifs.is_open()) return false;
    std::streamsize sz = ifs.tellg();
    if (sz <= 0) return false;
    ifs.seekg(0, std::ios::beg);
    out.resize(static_cast<size_t>(sz));
    return static_cast<bool>(ifs.read(reinterpret_cast<char*>(out.data()), sz));
}

D3D12_HEAP_PROPERTIES makeHeapProps(D3D12_HEAP_TYPE type) {
    D3D12_HEAP_PROPERTIES hp = {};
    hp.Type = type;
    hp.CPUPageProperty = D3D12_CPU_PAGE_PROPERTY_UNKNOWN;
    hp.MemoryPoolPreference = D3D12_MEMORY_POOL_UNKNOWN;
    hp.CreationNodeMask = 1;
    hp.VisibleNodeMask = 1;
    return hp;
}

D3D12_RESOURCE_DESC makeBufferDesc(uint64_t size, D3D12_RESOURCE_FLAGS flags = D3D12_RESOURCE_FLAG_NONE) {
    D3D12_RESOURCE_DESC d = {};
    d.Dimension = D3D12_RESOURCE_DIMENSION_BUFFER;
    d.Alignment = 0;
    d.Width = std::max<uint64_t>(size, 256);
    d.Height = 1;
    d.DepthOrArraySize = 1;
    d.MipLevels = 1;
    d.Format = DXGI_FORMAT_UNKNOWN;
    d.SampleDesc.Count = 1;
    d.Layout = D3D12_TEXTURE_LAYOUT_ROW_MAJOR;
    d.Flags = flags;
    return d;
}

D3D12_RESOURCE_BARRIER makeTransition(ID3D12Resource* res, D3D12_RESOURCE_STATES before, D3D12_RESOURCE_STATES after) {
    D3D12_RESOURCE_BARRIER b = {};
    b.Type = D3D12_RESOURCE_BARRIER_TYPE_TRANSITION;
    b.Transition.pResource = res;
    b.Transition.Subresource = D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES;
    b.Transition.StateBefore = before;
    b.Transition.StateAfter = after;
    return b;
}

D3D12_RESOURCE_BARRIER makeUavBarrier(ID3D12Resource* res) {
    D3D12_RESOURCE_BARRIER b = {};
    b.Type = D3D12_RESOURCE_BARRIER_TYPE_UAV;
    b.UAV.pResource = res;
    return b;
}

bool isProcessShuttingDown() {
    using FnShutdown = BOOLEAN(NTAPI*)();
    static FnShutdown fn = reinterpret_cast<FnShutdown>(
        GetProcAddress(GetModuleHandleW(L"ntdll.dll"), "RtlDllShutdownInProgress"));
    return fn ? (fn() != 0) : false;
}

std::wstring utf8ToWide(const std::string& s) {
    if (s.empty()) return std::wstring();
    int n = MultiByteToWideChar(CP_UTF8, 0, s.c_str(), -1, nullptr, 0);
    if (n <= 0) return std::wstring();
    std::wstring w(static_cast<size_t>(n - 1), L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s.c_str(), -1, &w[0], n);
    return w;
}

std::string wideToUtf8(const wchar_t* ws) {
    if (!ws || !ws[0]) return std::string();
    int n = WideCharToMultiByte(CP_UTF8, 0, ws, -1, nullptr, 0, nullptr, nullptr);
    if (n <= 1) return std::string();
    std::string out(static_cast<size_t>(n - 1), '\0');
    WideCharToMultiByte(CP_UTF8, 0, ws, -1, &out[0], n, nullptr, nullptr);
    return out;
}

void mul4x4d(const double a[16], const double b[16], double out[16]) {
    double tmp[16];
    for (int r = 0; r < 4; ++r) {
        for (int c = 0; c < 4; ++c) {
            double s = 0.0;
            for (int k = 0; k < 4; ++k) {
                s += a[r * 4 + k] * b[k * 4 + c];
            }
            tmp[r * 4 + c] = s;
        }
    }
    std::memcpy(out, tmp, sizeof(tmp));
}

bool invert4x4d(const double m[16], double out[16]) {
    double a[4][8] = {};
    for (int r = 0; r < 4; ++r) {
        for (int c = 0; c < 4; ++c) {
            a[r][c] = m[r * 4 + c];
            a[r][c + 4] = (r == c) ? 1.0 : 0.0;
        }
    }
    for (int col = 0; col < 4; ++col) {
        int piv = col;
        double maxAbs = std::fabs(a[col][col]);
        for (int r = col + 1; r < 4; ++r) {
            double v = std::fabs(a[r][col]);
            if (v > maxAbs) { maxAbs = v; piv = r; }
        }
        if (maxAbs < 1e-14 || !std::isfinite(maxAbs)) return false;
        if (piv != col) {
            for (int c = 0; c < 8; ++c) std::swap(a[col][c], a[piv][c]);
        }
        double invDiag = 1.0 / a[col][col];
        for (int c = 0; c < 8; ++c) a[col][c] *= invDiag;
        for (int r = 0; r < 4; ++r) {
            if (r == col) continue;
            double f = a[r][col];
            if (f == 0.0) continue;
            for (int c = 0; c < 8; ++c) a[r][c] -= f * a[col][c];
        }
    }
    for (int r = 0; r < 4; ++r) {
        for (int c = 0; c < 4; ++c) {
            double v = a[r][c + 4];
            if (!std::isfinite(v)) return false;
            out[r * 4 + c] = v;
        }
    }
    return true;
}

bool fileExistsW(const std::wstring& path) {
    if (path.empty()) return false;
    DWORD attr = GetFileAttributesW(path.c_str());
    return (attr != INVALID_FILE_ATTRIBUTES) && ((attr & FILE_ATTRIBUTE_DIRECTORY) == 0);
}

std::wstring parentDirW(const std::wstring& p) {
    size_t pos = p.find_last_of(L"\\/");
    return (pos == std::wstring::npos) ? std::wstring() : p.substr(0, pos);
}

std::wstring findOidnDllPath(const std::string& hintDir) {
    // 1. Explicit env override: REATOON_OIDN_DIR
    wchar_t envBuf[1024] = {};
    DWORD envLen = GetEnvironmentVariableW(L"REATOON_OIDN_DIR", envBuf, 1024);
    if (envLen > 0 && envLen < 1024) {
        std::wstring p = std::wstring(envBuf) + L"\\OpenImageDenoise.dll";
        if (fileExistsW(p)) return p;
    }

    // 2. Relative to hintDir (shaderDir) and this plugin DLL's directory
    auto checkDir = [](const std::wstring& dir) -> std::wstring {
        if (dir.empty()) return std::wstring();
        std::wstring a = dir + L"\\OpenImageDenoise.dll";
        if (fileExistsW(a)) return a;
        std::wstring b = dir + L"\\oidn\\OpenImageDenoise.dll";
        if (fileExistsW(b)) return b;
        return std::wstring();
    };
    if (!hintDir.empty()) {
        std::wstring d = utf8ToWide(hintDir);
        for (int up = 0; up < 4 && !d.empty(); ++up) {
            std::wstring found = checkDir(d);
            if (!found.empty()) return found;
            std::wstring plug = checkDir(d + L"\\plug-ins");
            if (!plug.empty()) return plug;
            d = parentDirW(d);
        }
    }
    HMODULE hSelf = nullptr;
    if (GetModuleHandleExW(
            GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
            reinterpret_cast<LPCWSTR>(&findOidnDllPath),
            &hSelf) && hSelf) {
        wchar_t modPath[MAX_PATH] = {};
        if (GetModuleFileNameW(hSelf, modPath, MAX_PATH) > 0) {
            std::wstring md = parentDirW(modPath);
            for (int up = 0; up < 3 && !md.empty(); ++up) {
                std::wstring found = checkDir(md);
                if (!found.empty()) return found;
                md = parentDirW(md);
            }
        }
    }

    // 3. Blender Foundation shared OIDN 2.x (includes CUDA GPU + CPU backends, newest version first)
    const wchar_t* blenderBase = L"C:\\Program Files\\Blender Foundation";
    WIN32_FIND_DATAW fd = {};
    HANDLE hFind = FindFirstFileW((std::wstring(blenderBase) + L"\\Blender *").c_str(), &fd);
    if (hFind != INVALID_HANDLE_VALUE) {
        std::vector<std::wstring> dirs;
        do {
            if (fd.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) {
                dirs.push_back(std::wstring(blenderBase) + L"\\" + fd.cFileName);
            }
        } while (FindNextFileW(hFind, &fd));
        FindClose(hFind);
        std::sort(dirs.begin(), dirs.end(), std::greater<std::wstring>());
        for (const auto& bdir : dirs) {
            std::wstring p1 = bdir + L"\\blender.shared\\OpenImageDenoise.dll";
            if (fileExistsW(p1)) return p1;
            std::wstring p2 = bdir + L"\\OpenImageDenoise.dll";
            if (fileExistsW(p2)) return p2;
        }
    }

    // 4. System PATH
    wchar_t pathBuf[MAX_PATH] = {};
    if (SearchPathW(nullptr, L"OpenImageDenoise.dll", nullptr, MAX_PATH, pathBuf, nullptr) > 0) {
        return std::wstring(pathBuf);
    }
    return std::wstring();
}

// Dynamic Intel Open Image Denoise 2.x C API wrapper (zero link-time dependency, safe isolated DLL search)
struct OidnBackend {
    static constexpr int kDevDefault = 0;
    static constexpr int kDevCpu = 1;
    static constexpr int kDevSycl = 2;
    static constexpr int kDevCuda = 3;
    static constexpr int kDevHip = 4;

    static constexpr int kFmtFloat3 = 3;
    static constexpr int kFmtHalf3 = 259; // OIDN 2.x: (1 << 8) + 3

    static constexpr int kQualityBalanced = 5;
    static constexpr int kQualityHigh = 6;

    using FnNewDevice = void* (*)(int);
    using FnCommitDevice = void (*)(void*);
    using FnGetDeviceInt = int (*)(void*, const char*);
    using FnGetDeviceError = int (*)(void*, const char**);
    using FnReleaseDevice = void (*)(void*);
    using FnNewBuffer = void* (*)(void*, size_t);
    using FnWriteBuffer = void (*)(void*, size_t, size_t, const void*);
    using FnReadBuffer = void (*)(void*, size_t, size_t, void*);
    using FnReleaseBuffer = void (*)(void*);
    using FnNewFilter = void* (*)(void*, const char*);
    using FnSetFilterImage = void (*)(void*, const char*, void*, int, size_t, size_t, size_t, size_t, size_t);
    using FnSetFilterBool = void (*)(void*, const char*, bool);
    using FnSetFilterInt = void (*)(void*, const char*, int);
    using FnCommitFilter = void (*)(void*);
    using FnExecuteFilter = void (*)(void*);
    using FnReleaseFilter = void (*)(void*);

    HMODULE hLib = nullptr;
    FnNewDevice fnNewDevice = nullptr;
    FnCommitDevice fnCommitDevice = nullptr;
    FnGetDeviceInt fnGetDeviceInt = nullptr;
    FnGetDeviceError fnGetDeviceError = nullptr;
    FnReleaseDevice fnReleaseDevice = nullptr;
    FnNewBuffer fnNewBuffer = nullptr;
    FnWriteBuffer fnWriteBuffer = nullptr;
    FnReadBuffer fnReadBuffer = nullptr;
    FnReleaseBuffer fnReleaseBuffer = nullptr;
    FnNewFilter fnNewFilter = nullptr;
    FnSetFilterImage fnSetFilterImage = nullptr;
    FnSetFilterBool fnSetFilterBool = nullptr;
    FnSetFilterInt fnSetFilterInt = nullptr;
    FnCommitFilter fnCommitFilter = nullptr;
    FnExecuteFilter fnExecuteFilter = nullptr;
    FnReleaseFilter fnReleaseFilter = nullptr;

    void* device = nullptr;
    void* filter = nullptr;
    void* colorBuf = nullptr;
    void* albedoBuf = nullptr;
    void* normalBuf = nullptr;
    uint32_t bufW = 0;
    uint32_t bufH = 0;
    int committedQuality = 0;
    int deviceType = 0;
    bool available = false;
    std::string status = "OIDN unavailable";

    bool init(const std::string& hintDir) {
        if (available) return true;
        std::wstring dllPath = findOidnDllPath(hintDir);
        if (dllPath.empty()) {
            status = "OIDN DLL not found";
            return false;
        }
        // Load with isolated DLL directory so OpenImageDenoise_core/cuda/cpu/tbb12 resolve cleanly without touching Maya's global PATH
        hLib = LoadLibraryExW(dllPath.c_str(), nullptr, LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_DEFAULT_DIRS);
        if (!hLib) {
            hLib = LoadLibraryW(dllPath.c_str());
        }
        if (!hLib) {
            status = "Failed to load OpenImageDenoise.dll";
            return false;
        }

        auto loadSym = [&](auto& fn, const char* name) -> bool {
            fn = reinterpret_cast<std::decay_t<decltype(fn)>>(GetProcAddress(hLib, name));
            return fn != nullptr;
        };
        bool ok =
            loadSym(fnNewDevice, "oidnNewDevice") &&
            loadSym(fnCommitDevice, "oidnCommitDevice") &&
            loadSym(fnGetDeviceInt, "oidnGetDeviceInt") &&
            loadSym(fnGetDeviceError, "oidnGetDeviceError") &&
            loadSym(fnReleaseDevice, "oidnReleaseDevice") &&
            loadSym(fnNewBuffer, "oidnNewBuffer") &&
            loadSym(fnWriteBuffer, "oidnWriteBuffer") &&
            loadSym(fnReadBuffer, "oidnReadBuffer") &&
            loadSym(fnReleaseBuffer, "oidnReleaseBuffer") &&
            loadSym(fnNewFilter, "oidnNewFilter") &&
            loadSym(fnSetFilterImage, "oidnSetFilterImage") &&
            loadSym(fnSetFilterBool, "oidnSetFilterBool") &&
            loadSym(fnSetFilterInt, "oidnSetFilterInt") &&
            loadSym(fnCommitFilter, "oidnCommitFilter") &&
            loadSym(fnExecuteFilter, "oidnExecuteFilter") &&
            loadSym(fnReleaseFilter, "oidnReleaseFilter");
        if (!ok) {
            status = "OIDN 2.x C API symbols missing";
            shutdown();
            return false;
        }

        device = fnNewDevice(kDevDefault);
        if (!device) {
            device = fnNewDevice(kDevCpu);
        }
        if (!device) {
            status = "oidnNewDevice failed";
            shutdown();
            return false;
        }
        fnCommitDevice(device);
        const char* errMsg = nullptr;
        if (fnGetDeviceError(device, &errMsg) != 0) {
            status = errMsg ? std::string("OIDN init error: ") + errMsg : "OIDN commit failed";
            shutdown();
            return false;
        }

        deviceType = fnGetDeviceInt(device, "type");
        int ver = fnGetDeviceInt(device, "version");
        int maj = ver / 10000;
        int min = (ver / 100) % 100;
        int pat = ver % 100;
        const char* devName = (deviceType == kDevCuda) ? "CUDA GPU" :
                              (deviceType == kDevHip)  ? "HIP GPU" :
                              (deviceType == kDevSycl) ? "SYCL GPU" :
                              (deviceType == kDevCpu)  ? "CPU" : "Device";
        std::ostringstream oss;
        oss << "Intel OIDN " << maj << "." << min << "." << pat << " (" << devName << ")";
        status = oss.str();
        available = true;
        return true;
    }

    void releaseFilterAndBuffers() {
        if (filter && fnReleaseFilter) { fnReleaseFilter(filter); filter = nullptr; }
        if (colorBuf && fnReleaseBuffer) { fnReleaseBuffer(colorBuf); colorBuf = nullptr; }
        if (albedoBuf && fnReleaseBuffer) { fnReleaseBuffer(albedoBuf); albedoBuf = nullptr; }
        if (normalBuf && fnReleaseBuffer) { fnReleaseBuffer(normalBuf); normalBuf = nullptr; }
        bufW = 0;
        bufH = 0;
        committedQuality = 0;
    }

    void shutdown() {
        if (isProcessShuttingDown()) {
            // During ExitProcess/LdrShutdownProcess, nvcuda/OIDN DLLs are already detaching; skip CUDA teardown to prevent exit crash!
            filter = nullptr; colorBuf = nullptr; albedoBuf = nullptr; normalBuf = nullptr;
            device = nullptr; hLib = nullptr;
            available = false;
            deviceType = 0;
            return;
        }
        releaseFilterAndBuffers();
        if (device && fnReleaseDevice) { fnReleaseDevice(device); device = nullptr; }
        if (hLib) { FreeLibrary(hLib); hLib = nullptr; }
        available = false;
        deviceType = 0;
    }

    bool ensureFilter(uint32_t w, uint32_t h, int quality) {
        if (!available || !device || w == 0 || h == 0) return false;
        if (bufW != w || bufH != h || !filter || !colorBuf || !albedoBuf || !normalBuf) {
            releaseFilterAndBuffers();
            size_t nPx = static_cast<size_t>(w) * static_cast<size_t>(h);
            colorBuf = fnNewBuffer(device, nPx * 8u);
            albedoBuf = fnNewBuffer(device, nPx * 8u);
            normalBuf = fnNewBuffer(device, nPx * 16u);
            filter = fnNewFilter(device, "RT");
            if (!colorBuf || !albedoBuf || !normalBuf || !filter) {
                releaseFilterAndBuffers();
                return false;
            }
            size_t rowHalf = static_cast<size_t>(w) * 8u;
            size_t rowFloat = static_cast<size_t>(w) * 16u;
            // In-place HALF3 on RGBA16F (stride=8B): zero conversion and exact hitAlpha preservation!
            fnSetFilterImage(filter, "color", colorBuf, kFmtHalf3, w, h, 0, 8u, rowHalf);
            fnSetFilterImage(filter, "albedo", albedoBuf, kFmtHalf3, w, h, 0, 8u, rowHalf);
            fnSetFilterImage(filter, "normal", normalBuf, kFmtFloat3, w, h, 0, 16u, rowFloat);
            fnSetFilterImage(filter, "output", colorBuf, kFmtHalf3, w, h, 0, 8u, rowHalf);
            fnSetFilterBool(filter, "hdr", true);
            fnSetFilterBool(filter, "cleanAux", true);
            fnSetFilterInt(filter, "quality", quality);
            fnCommitFilter(filter);
            const char* errMsg = nullptr;
            if (fnGetDeviceError(device, &errMsg) != 0) {
                releaseFilterAndBuffers();
                return false;
            }
            bufW = w;
            bufH = h;
            committedQuality = quality;
            return true;
        }
        if (committedQuality != quality) {
            fnSetFilterInt(filter, "quality", quality);
            fnCommitFilter(filter);
            const char* errMsg = nullptr;
            if (fnGetDeviceError(device, &errMsg) != 0) {
                return false;
            }
            committedQuality = quality;
        }
        return true;
    }

    void uploadAux(const uint16_t* albedoRgba16f, const float* normDepthRgba32f, uint32_t w, uint32_t h) {
        if (!available || !albedoBuf || !normalBuf) return;
        size_t nPx = static_cast<size_t>(w) * static_cast<size_t>(h);
        fnWriteBuffer(albedoBuf, 0, nPx * 8u, albedoRgba16f);
        fnWriteBuffer(normalBuf, 0, nPx * 16u, normDepthRgba32f);
    }

    bool executeInPlace(uint16_t* colorRgba16f, uint32_t w, uint32_t h) {
        if (!available || !filter || !colorBuf) return false;
        size_t bytes = static_cast<size_t>(w) * static_cast<size_t>(h) * 8u;
        fnWriteBuffer(colorBuf, 0, bytes, colorRgba16f);
        fnExecuteFilter(filter);
        const char* errMsg = nullptr;
        if (fnGetDeviceError(device, &errMsg) != 0) {
            return false;
        }
        fnReadBuffer(colorBuf, 0, bytes, colorRgba16f);
        return true;
    }
};

std::wstring findNgxDllDir(const std::string& hintDir, const wchar_t* dllFile) {
    wchar_t envBuf[1024] = {};
    DWORD envLen = GetEnvironmentVariableW(L"REATOON_DLSS_DIR", envBuf, 1024);
    if (envLen > 0 && envLen < 1024) {
        std::wstring d(envBuf);
        if (fileExistsW(d + L"\\" + dllFile)) return d;
    }
    HMODULE hSelf = nullptr;
    if (GetModuleHandleExW(
            GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
            reinterpret_cast<LPCWSTR>(&findNgxDllDir),
            &hSelf) && hSelf) {
        wchar_t modPath[MAX_PATH] = {};
        if (GetModuleFileNameW(hSelf, modPath, MAX_PATH) > 0) {
            std::wstring md = parentDirW(modPath);
            for (int up = 0; up < 3 && !md.empty(); ++up) {
                if (fileExistsW(md + L"\\" + dllFile)) return md;
                if (fileExistsW(md + L"\\dlss\\" + dllFile)) return md + L"\\dlss";
                md = parentDirW(md);
            }
        }
    }
    if (!hintDir.empty()) {
        std::wstring d = utf8ToWide(hintDir);
        for (int up = 0; up < 4 && !d.empty(); ++up) {
            if (fileExistsW(d + L"\\" + dllFile)) return d;
            if (fileExistsW(d + L"\\plug-ins\\2025\\" + dllFile)) return d + L"\\plug-ins\\2025";
            d = parentDirW(d);
        }
    }
    return std::wstring();
}

std::wstring findDlssDllDir(const std::string& hintDir) {
    return findNgxDllDir(hintDir, L"nvngx_dlss.dll");
}

std::wstring findDlssRrDllDir(const std::string& hintDir) {
    return findNgxDllDir(hintDir, L"nvngx_dlssd.dll");
}

std::wstring findDlssFgDllDir(const std::string& hintDir) {
    return findNgxDllDir(hintDir, L"nvngx_dlssg.dll");
}

// NVIDIA DLSS 4.5+ (v310.9.16 Super Resolution K/L/M & Ray Reconstruction RR2 Preset F) DX12 Backend
struct TemporalTargets {
    ComPtr<ID3D12Resource> outTex;          // RGBA16F (displayW x displayH)
    ComPtr<ID3D12Resource> outReadback;     // readback (displayW x displayH)
    uint8_t* outReadbackPtr = nullptr;      // persistently mapped for zero-copy glTexSubImage2D!
    ComPtr<ID3D12Resource> inUploadBuf;     // staging upload (renderW x renderH) for OIDN -> DLSS path
    uint8_t* inUploadPtr = nullptr;
    uint32_t outRowPitch = 0;
    uint32_t inUploadPitch = 0;

    void releaseTargets() {
        if (inUploadBuf && inUploadPtr) { inUploadBuf->Unmap(0, nullptr); inUploadPtr = nullptr; }
        if (outReadback && outReadbackPtr) { D3D12_RANGE wr = { 0, 0 }; outReadback->Unmap(0, &wr); outReadbackPtr = nullptr; }
        inUploadBuf.Reset();
        outTex.Reset();
        outReadback.Reset();
        inUploadPitch = outRowPitch = 0;
    }

    bool allocateTargets(ID3D12Device* dev, uint32_t rw, uint32_t rh, uint32_t dw, uint32_t dh,
                         bool allocateInputUpload = true) {
        releaseTargets();
        D3D12_RESOURCE_DESC td = {};
        td.Dimension = D3D12_RESOURCE_DIMENSION_TEXTURE2D;
        td.Width = dw;
        td.Height = dh;
        td.DepthOrArraySize = 1;
        td.MipLevels = 1;
        td.Format = DXGI_FORMAT_R16G16B16A16_FLOAT;
        td.SampleDesc.Count = 1;
        td.Flags = D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS;
        auto hpDef = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
        if (FAILED(dev->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &td, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, nullptr, IID_PPV_ARGS(&outTex)))) {
            releaseTargets();
            return false;
        }
        outRowPitch = static_cast<uint32_t>(alignUp(static_cast<uint64_t>(dw) * 8u, D3D12_TEXTURE_DATA_PITCH_ALIGNMENT));
        auto hpRb = makeHeapProps(D3D12_HEAP_TYPE_READBACK);
        auto rdRb = makeBufferDesc(static_cast<uint64_t>(outRowPitch) * dh);
        if (FAILED(dev->CreateCommittedResource(&hpRb, D3D12_HEAP_FLAG_NONE, &rdRb, D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&outReadback)))) {
            releaseTargets();
            return false;
        }
        if (FAILED(outReadback->Map(0, nullptr, reinterpret_cast<void**>(&outReadbackPtr)))) {
            releaseTargets();
            return false;
        }
        if (!allocateInputUpload) return true;
        inUploadPitch = static_cast<uint32_t>(alignUp(static_cast<uint64_t>(rw) * 8u, D3D12_TEXTURE_DATA_PITCH_ALIGNMENT));
        auto hpUp = makeHeapProps(D3D12_HEAP_TYPE_UPLOAD);
        auto rdUp = makeBufferDesc(static_cast<uint64_t>(inUploadPitch) * rh);
        if (FAILED(dev->CreateCommittedResource(&hpUp, D3D12_HEAP_FLAG_NONE, &rdUp, D3D12_RESOURCE_STATE_GENERIC_READ, nullptr, IID_PPV_ARGS(&inUploadBuf)))) {
            releaseTargets();
            return false;
        }
        D3D12_RANGE zr = { 0, 0 };
        if (FAILED(inUploadBuf->Map(0, &zr, reinterpret_cast<void**>(&inUploadPtr)))) {
            releaseTargets();
            return false;
        }

        return true;
    }
};

struct DlssBackend : TemporalTargets {
    bool available = false;
    bool rrAvailable = false;
    bool upscalesAlpha = false;
    bool curIsRr = false;
    bool ngxInited = false;
    std::string status = "DLSS unavailable";
    uint32_t curRenderW = 0;
    uint32_t curRenderH = 0;
    uint32_t curDisplayW = 0;
    uint32_t curDisplayH = 0;
    uint32_t curMode = 0;

    float lastViewMtx[16] = {};
    float lastProjMtx[16] = {};

#ifdef REATOON_HAS_DLSS
    ID3D12Device* devRef = nullptr;
    NVSDK_NGX_Parameter* params = nullptr;
    NVSDK_NGX_Handle* handle = nullptr;

    static NVSDK_NGX_PerfQuality_Value modeToPerfQuality(uint32_t mode) {
        switch (mode) {
            case 1u: return NVSDK_NGX_PerfQuality_Value_DLAA;
            case 2u: return NVSDK_NGX_PerfQuality_Value_MaxQuality;
            case 3u: return NVSDK_NGX_PerfQuality_Value_Balanced;
            case 4u: return NVSDK_NGX_PerfQuality_Value_MaxPerf;
            case 5u: return NVSDK_NGX_PerfQuality_Value_UltraPerformance;
            default: return NVSDK_NGX_PerfQuality_Value_MaxPerf;
        }
    }

    bool init(ID3D12Device* dev, const std::string& hintDir) {
        if (available || rrAvailable || ngxInited) return true;
        if (!dev) return false;
        devRef = dev;

        std::wstring dllDir = findDlssDllDir(hintDir);
        std::wstring rrDir = findDlssRrDllDir(hintDir);
        std::wstring fgDir = findDlssFgDllDir(hintDir);
        wchar_t tmpPath[MAX_PATH] = {};
        GetTempPathW(MAX_PATH, tmpPath);
        std::wstring appDataDir = std::wstring(tmpPath) + L"ReaToonNGX";
        CreateDirectoryW(appDataDir.c_str(), nullptr);

        NVSDK_NGX_FeatureCommonInfo commonInfo = {};
        const wchar_t* searchPaths[3] = {};
        unsigned int numPaths = 0;
        auto addPath = [&](const std::wstring& p) {
            if (p.empty() || numPaths >= 3) return;
            for (unsigned int i = 0; i < numPaths; ++i) {
                if (p == searchPaths[i]) return;
            }
            searchPaths[numPaths++] = p.c_str();
        };
        addPath(dllDir);
        addPath(rrDir);
        addPath(fgDir);
        commonInfo.PathListInfo.Path = (numPaths > 0) ? searchPaths : nullptr;
        commonInfo.PathListInfo.Length = numPaths;
        commonInfo.LoggingInfo.LoggingCallback = nullptr;
        commonInfo.LoggingInfo.MinimumLoggingLevel = NVSDK_NGX_LOGGING_LEVEL_OFF;
        commonInfo.LoggingInfo.DisableOtherLoggingSinks = false;

        NVSDK_NGX_Result res = NVSDK_NGX_D3D12_Init_with_ProjectID(
            "a0f57b54-1daf-4934-90ae-c4035c19df04",
            NVSDK_NGX_ENGINE_TYPE_CUSTOM,
            "1.0.0",
            appDataDir.c_str(),
            dev,
            &commonInfo,
            NVSDK_NGX_Version_API
        );
        if (NVSDK_NGX_FAILED(res)) {
            res = NVSDK_NGX_D3D12_Init(
                231313132,
                appDataDir.c_str(),
                dev,
                &commonInfo,
                NVSDK_NGX_Version_API
            );
        }
        if (NVSDK_NGX_FAILED(res)) {
            char hexBuf[96] = {};
            snprintf(hexBuf, sizeof(hexBuf), "DLSS NGX init failed (0x%08X)", static_cast<unsigned>(res));
            status = hexBuf;
            return false;
        }
        ngxInited = true;

        res = NVSDK_NGX_D3D12_GetCapabilityParameters(&params);
        if (NVSDK_NGX_FAILED(res) || !params) {
            char hexBuf[96] = {};
            snprintf(hexBuf, sizeof(hexBuf), "DLSS capability query failed (0x%08X)", static_cast<unsigned>(res));
            status = hexBuf;
            shutdown();
            return false;
        }
        int dlssSupported = 0;
        int rrSupported = 0;
        int fgSupported = 0;
        params->Get(NVSDK_NGX_Parameter_SuperSampling_Available, &dlssSupported);
        params->Get(NVSDK_NGX_Parameter_SuperSamplingDenoising_Available, &rrSupported);
        params->Get("FrameGeneration.Available", &fgSupported);
        if (!dlssSupported && !rrSupported && !fgSupported) {
            int needsUpdatedDriver = 0;
            params->Get(NVSDK_NGX_Parameter_SuperSampling_NeedsUpdatedDriver, &needsUpdatedDriver);
            char hexBuf[128] = {};
            snprintf(hexBuf, sizeof(hexBuf), "DLSS not supported (sr=%d, rr=%d, fg=%d, needsDrv=%d)", dlssSupported, rrSupported, fgSupported, needsUpdatedDriver);
            status = hexBuf;
            shutdown();
            return false;
        }

        available = (dlssSupported != 0);
        rrAvailable = (rrSupported != 0);
        if (available && rrAvailable) {
            status = "NVIDIA DLSS 4.5+ SR (K/L/M) & Ray Reconstruction (RR2)";
        } else if (rrAvailable) {
            status = "NVIDIA DLSS 4.5+ Ray Reconstruction (RR2)";
        } else if (available) {
            status = "NVIDIA DLSS 4.5+ Super Resolution (K/L/M)";
        } else {
            status = "NVIDIA NGX active (Frame Generation only)";
        }
        return true;
    }

    bool getOptimalRenderSize(uint32_t displayW, uint32_t displayH, uint32_t mode, bool forRr, uint32_t& outW, uint32_t& outH) {
        if ((!available && !rrAvailable) || !params || mode == 0u) return false;
        unsigned int optW = displayW, optH = displayH;
        unsigned int maxW = displayW, maxH = displayH, minW = 64u, minH = 64u;
        float sharpness = 0.0f;
        NVSDK_NGX_Result res = (forRr && rrAvailable)
            ? NGX_DLSSD_GET_OPTIMAL_SETTINGS(
                params, displayW, displayH, modeToPerfQuality(mode),
                &optW, &optH, &maxW, &maxH, &minW, &minH, &sharpness)
            : NGX_DLSS_GET_OPTIMAL_SETTINGS(
                params, displayW, displayH, modeToPerfQuality(mode),
                &optW, &optH, &maxW, &maxH, &minW, &minH, &sharpness);
        if (NVSDK_NGX_FAILED(res) || optW == 0u || optH == 0u) {
            // Safe fallback ratios
            static const float kRatios[6] = { 1.0f, 1.0f, 0.6667f, 0.58f, 0.50f, 0.3333f };
            float r = (mode <= 5u) ? kRatios[mode] : 0.5f;
            optW = static_cast<unsigned int>(std::max(64.0f, std::round(displayW * r)));
            optH = static_cast<unsigned int>(std::max(64.0f, std::round(displayH * r)));
        }
        outW = std::clamp<uint32_t>(optW, 64u, displayW);
        outH = std::clamp<uint32_t>(optH, 64u, displayH);
        return true;
    }

    void releaseFeature() {
        if (handle) {
            NVSDK_NGX_D3D12_ReleaseFeature(handle);
            handle = nullptr;
        }
        releaseTargets();
        curRenderW = curRenderH = curDisplayW = curDisplayH = curMode = 0;
        curIsRr = false;
        outRowPitch = inUploadPitch = 0;
    }

    bool ensureFeature(
        ID3D12Device* dev,
        ID3D12CommandAllocator* alloc,
        ID3D12GraphicsCommandList* cmdList,
        ID3D12CommandQueue* queue,
        const std::function<void()>& waitFn,
        uint32_t rw, uint32_t rh, uint32_t dw, uint32_t dh, uint32_t mode,
        bool useRr
    ) {
        if (useRr ? !rrAvailable : !available) return false;
        if (!params || !dev) return false;
        if (handle && outTex && outReadback && inUploadBuf &&
            curIsRr == useRr &&
            curRenderW == rw && curRenderH == rh &&
            curDisplayW == dw && curDisplayH == dh &&
            curMode == mode) {
            return true;
        }
        waitFn();
        releaseFeature();

        auto tryCreate = [&](bool withAlpha, unsigned int rrPreset) -> bool {
            alloc->Reset();
            cmdList->Reset(alloc, nullptr);
            NVSDK_NGX_Result r = NVSDK_NGX_Result_Fail;
            if (useRr) {
                NVSDK_NGX_Parameter_SetUI(params, NVSDK_NGX_Parameter_RayReconstruction_Hint_Render_Preset_DLAA, rrPreset);
                NVSDK_NGX_Parameter_SetUI(params, NVSDK_NGX_Parameter_RayReconstruction_Hint_Render_Preset_Quality, rrPreset);
                NVSDK_NGX_Parameter_SetUI(params, NVSDK_NGX_Parameter_RayReconstruction_Hint_Render_Preset_Balanced, rrPreset);
                NVSDK_NGX_Parameter_SetUI(params, NVSDK_NGX_Parameter_RayReconstruction_Hint_Render_Preset_Performance, rrPreset);
                NVSDK_NGX_Parameter_SetUI(params, NVSDK_NGX_Parameter_RayReconstruction_Hint_Render_Preset_UltraPerformance, rrPreset);

                NVSDK_NGX_DLSSD_Create_Params cp = {};
                cp.InDenoiseMode = NVSDK_NGX_DLSS_Denoise_Mode_DLUnified;
                cp.InRoughnessMode = NVSDK_NGX_DLSS_Roughness_Mode_Packed;
                cp.InUseHWDepth = NVSDK_NGX_DLSS_Depth_Type_HW;
                cp.InWidth = rw;
                cp.InHeight = rh;
                cp.InTargetWidth = dw;
                cp.InTargetHeight = dh;
                cp.InPerfQualityValue = modeToPerfQuality(mode);
                cp.InFeatureCreateFlags = NVSDK_NGX_DLSS_Feature_Flags_IsHDR
                                        | NVSDK_NGX_DLSS_Feature_Flags_MVLowRes
                                        | NVSDK_NGX_DLSS_Feature_Flags_DepthInverted
                                        | NVSDK_NGX_DLSS_Feature_Flags_AutoExposure
                                        | (withAlpha ? NVSDK_NGX_DLSS_Feature_Flags_AlphaUpscaling : 0);
                r = NGX_D3D12_CREATE_DLSSD_EXT(cmdList, 1, 1, &handle, params, &cp);
            } else {
                NVSDK_NGX_Parameter_SetUI(params, NVSDK_NGX_Parameter_DLSS_Hint_Render_Preset_DLAA, NVSDK_NGX_DLSS_Hint_Render_Preset_K);
                NVSDK_NGX_Parameter_SetUI(params, NVSDK_NGX_Parameter_DLSS_Hint_Render_Preset_Quality, NVSDK_NGX_DLSS_Hint_Render_Preset_K);
                NVSDK_NGX_Parameter_SetUI(params, NVSDK_NGX_Parameter_DLSS_Hint_Render_Preset_Balanced, NVSDK_NGX_DLSS_Hint_Render_Preset_K);
                NVSDK_NGX_Parameter_SetUI(params, NVSDK_NGX_Parameter_DLSS_Hint_Render_Preset_Performance, NVSDK_NGX_DLSS_Hint_Render_Preset_M);
                NVSDK_NGX_Parameter_SetUI(params, NVSDK_NGX_Parameter_DLSS_Hint_Render_Preset_UltraPerformance, NVSDK_NGX_DLSS_Hint_Render_Preset_L);

                NVSDK_NGX_DLSS_Create_Params cp = {};
                cp.Feature.InWidth = rw;
                cp.Feature.InHeight = rh;
                cp.Feature.InTargetWidth = dw;
                cp.Feature.InTargetHeight = dh;
                cp.Feature.InPerfQualityValue = modeToPerfQuality(mode);
                cp.InFeatureCreateFlags = NVSDK_NGX_DLSS_Feature_Flags_IsHDR
                                        | NVSDK_NGX_DLSS_Feature_Flags_MVLowRes
                                        | NVSDK_NGX_DLSS_Feature_Flags_DepthInverted
                                        | NVSDK_NGX_DLSS_Feature_Flags_AutoExposure
                                        | (withAlpha ? NVSDK_NGX_DLSS_Feature_Flags_AlphaUpscaling : 0);
                r = NGX_D3D12_CREATE_DLSS_EXT(cmdList, 1, 1, &handle, params, &cp);
            }
            cmdList->Close();
            if (NVSDK_NGX_FAILED(r) || !handle) {
                return false;
            }
            ID3D12CommandList* lists[] = { cmdList };
            queue->ExecuteCommandLists(1, lists);
            waitFn();
            return true;
        };

        bool created = false;
        if (useRr) {
            upscalesAlpha = true;
            created = tryCreate(true, NVSDK_NGX_RayReconstruction_Hint_Render_Preset_F);
            if (!created) { upscalesAlpha = false; created = tryCreate(false, NVSDK_NGX_RayReconstruction_Hint_Render_Preset_F); }
            if (!created) { upscalesAlpha = true; created = tryCreate(true, NVSDK_NGX_RayReconstruction_Hint_Render_Preset_Default); }
            if (!created) { upscalesAlpha = false; created = tryCreate(false, NVSDK_NGX_RayReconstruction_Hint_Render_Preset_Default); }
        } else {
            upscalesAlpha = true;
            created = tryCreate(true, 0u);
            if (!created) { upscalesAlpha = false; created = tryCreate(false, 0u); }
        }
        if (!created) {
            releaseFeature();
            return false;
        }

        if (!allocateTargets(dev, rw, rh, dw, dh)) {
            releaseFeature();
            return false;
        }
        curRenderW = rw; curRenderH = rh;
        curDisplayW = dw; curDisplayH = dh;
        curMode = mode;
        curIsRr = useRr;
        return true;
    }

    bool evaluate(
        ID3D12GraphicsCommandList* cmdList,
        ID3D12Resource* colorTex,
        ID3D12Resource* depthTex,
        ID3D12Resource* mvTex,
        uint32_t rw, uint32_t rh,
        float jitterX, float jitterY,
        bool resetHistory
    ) {
        if (!available || !handle || curIsRr || !params || !outTex) return false;
        NVSDK_NGX_D3D12_DLSS_Eval_Params ep = {};
        ep.Feature.pInColor = colorTex;
        ep.Feature.pInOutput = outTex.Get();
        ep.Feature.InSharpness = 0.0f;
        ep.pInDepth = depthTex;
        ep.pInMotionVectors = mvTex;
        ep.InJitterOffsetX = jitterX;
        ep.InJitterOffsetY = jitterY;
        ep.InRenderSubrectDimensions.Width = rw;
        ep.InRenderSubrectDimensions.Height = rh;
        ep.InReset = resetHistory ? 1 : 0;
        ep.InMVScaleX = 1.0f;
        ep.InMVScaleY = 1.0f;
        ep.InPreExposure = 1.0f;
        ep.InExposureScale = 1.0f;
        NVSDK_NGX_Result r = NGX_D3D12_EVALUATE_DLSS_EXT(cmdList, handle, params, &ep);
        return NVSDK_NGX_SUCCEED(r);
    }

    bool evaluateRr(
        ID3D12GraphicsCommandList* cmdList,
        ID3D12Resource* colorTex,
        ID3D12Resource* diffAlbedoTex,
        ID3D12Resource* specAlbedoTex,
        ID3D12Resource* normRoughTex,
        ID3D12Resource* specHitDistTex,
        ID3D12Resource* depthTex,
        ID3D12Resource* mvTex,
        const float* worldToView16,
        const float* viewToClip16,
        uint32_t rw, uint32_t rh,
        float jitterX, float jitterY,
        float frameTimeDeltaMs,
        bool resetHistory
    ) {
        if (!rrAvailable || !handle || !curIsRr || !params || !outTex) return false;
        float* pViewPersist = nullptr;
        float* pProjPersist = nullptr;
        if (worldToView16 && viewToClip16) {
            std::memcpy(lastViewMtx, worldToView16, sizeof(lastViewMtx));
            std::memcpy(lastProjMtx, viewToClip16, sizeof(lastProjMtx));
            pViewPersist = lastViewMtx;
            pProjPersist = lastProjMtx;
        }
        NVSDK_NGX_D3D12_DLSSD_Eval_Params ep = {};
        ep.pInDiffuseAlbedo = diffAlbedoTex;
        ep.pInSpecularAlbedo = specAlbedoTex;
        ep.pInNormals = normRoughTex;
        ep.pInRoughness = nullptr; // Packed in pInNormals.w
        ep.pInSpecularHitDistance = specHitDistTex;
        ep.pInColor = colorTex;
        ep.pInOutput = outTex.Get();
        ep.pInDepth = depthTex;
        ep.pInMotionVectors = mvTex;
        ep.InJitterOffsetX = jitterX;
        ep.InJitterOffsetY = jitterY;
        ep.InRenderSubrectDimensions.Width = rw;
        ep.InRenderSubrectDimensions.Height = rh;
        ep.InReset = resetHistory ? 1 : 0;
        ep.InMVScaleX = 1.0f;
        ep.InMVScaleY = 1.0f;
        ep.InPreExposure = 1.0f;
        ep.InExposureScale = 1.0f;
        ep.pInWorldToViewMatrix = pViewPersist;
        ep.pInViewToClipMatrix = pProjPersist;
        ep.InFrameTimeDeltaInMsec = std::clamp(frameTimeDeltaMs, 4.0f, 100.0f);
        NVSDK_NGX_Result r = NGX_D3D12_EVALUATE_DLSSD_EXT(cmdList, handle, params, &ep);
        return NVSDK_NGX_SUCCEED(r);
    }

    void shutdown() {
        if (isProcessShuttingDown()) {
            handle = nullptr; params = nullptr; devRef = nullptr; ngxInited = false;
            inUploadPtr = nullptr; outReadbackPtr = nullptr; available = false; rrAvailable = false; curIsRr = false;
            return;
        }
        releaseFeature();
        if (params) {
            NVSDK_NGX_D3D12_DestroyParameters(params);
            params = nullptr;
        }
        if (ngxInited && devRef) {
            NVSDK_NGX_D3D12_Shutdown1(devRef);
            ngxInited = false;
        }
        devRef = nullptr;
        available = false;
        rrAvailable = false;
    }
#else
    bool init(ID3D12Device*, const std::string&) { return false; }
    bool getOptimalRenderSize(uint32_t, uint32_t, uint32_t, bool, uint32_t&, uint32_t&) { return false; }
    bool ensureFeature(ID3D12Device*, ID3D12CommandAllocator*, ID3D12GraphicsCommandList*, ID3D12CommandQueue*, const std::function<void()>&, uint32_t, uint32_t, uint32_t, uint32_t, uint32_t, bool) { return false; }
    bool evaluate(ID3D12GraphicsCommandList*, ID3D12Resource*, ID3D12Resource*, ID3D12Resource*, uint32_t, uint32_t, float, float, bool) { return false; }
    bool evaluateRr(ID3D12GraphicsCommandList*, ID3D12Resource*, ID3D12Resource*, ID3D12Resource*, ID3D12Resource*, ID3D12Resource*, ID3D12Resource*, ID3D12Resource*, const float*, const float*, uint32_t, uint32_t, float, float, float, bool) { return false; }
    void shutdown() { available = false; rrAvailable = false; ngxInited = false; }
#endif
};

// NVIDIA DLSS Frame Generation (DLSS 3 2x on RTX 40 / DLSS 4 & 4.5 Multi Frame Generation 2x-6x on RTX 50)
// Runs completely offscreen on DX12 without requiring IDXGISwapChain, using reversible ST.2084 PQ (R10G10B10A2)
// or Reinhard SDR (R8G8B8A8) compute shaders compiled via built-in d3dcompiler_47.dll.
struct DlssFgBackend {
    static constexpr uint32_t kMaxGeneratedFrames = 5u; // up to 6x (5 AI frames + 1 real frame)

    bool available = false;
    int maxMultiplier = 1;           // 1=unavail, 2=RTX 40, 4=RTX 50 DLSS 4, 6=RTX 50 DLSS 4.5
    int ngxMultiFrameCountMax = 1;
    std::string status = "DLSS Frame Generation unavailable";

    DXGI_FORMAT bbFormat = DXGI_FORMAT_R10G10B10A2_UNORM;
    bool usePqHdr = true;
    uint32_t curDisplayW = 0;
    uint32_t curDisplayH = 0;
    uint32_t curRenderW = 0;
    uint32_t curRenderH = 0;
    bool curDynRes = false;

    uint64_t backbufferFrameId = 0;
    bool hasPrevVpD3d = false;
    double prevVpD3d[16] = {};
    bool resetPending = true;

    uint32_t lastGeneratedCount = 0;
    uint32_t lastGeneratedW = 0;
    uint32_t lastGeneratedH = 0;
    std::string lastDiag = "uncalled";
    std::vector<uint16_t> hostGenFrames[kMaxGeneratedFrames];

    HMODULE hD3dCompiler = nullptr;
    ComPtr<ID3D12DescriptorHeap> fgDescHeap;
    uint32_t fgDescSize = 0;
    ComPtr<ID3D12RootSignature> convRootSig;
    ComPtr<ID3D12PipelineState> encodePso;
    ComPtr<ID3D12PipelineState> decodePso;
    ComPtr<ID3D12RootSignature> extMvecRootSig;
    ComPtr<ID3D12PipelineState> extMvecPso;

    ComPtr<ID3D12Resource> backbufferTex;     // dw x dh, bbFormat
    ComPtr<ID3D12Resource> outputRealTex;     // dw x dh, bbFormat
    ComPtr<ID3D12Resource> outputInterpTex;   // dw x dh, bbFormat
    ComPtr<ID3D12Resource> decodedTex;        // dw x dh, RGBA16F
    ComPtr<ID3D12Resource> disableInterpBuf;  // 256B UAV
    ComPtr<ID3D12Resource> disableInterpRb;   // 256B READBACK
    uint8_t* disableInterpRbPtr = nullptr;
    ComPtr<ID3D12Resource> genReadback[kMaxGeneratedFrames];
    uint8_t* genReadbackPtr[kMaxGeneratedFrames] = {};
    uint32_t genRowPitch = 0;

    // External full-viewport (RTX + aiToon) FG staging & camera motion-vector resources
    ComPtr<ID3D12Resource> extColorTex;       // extW x extH, RGBA16F
    ComPtr<ID3D12Resource> extDepthTex;       // extW x extH, R32_FLOAT
    ComPtr<ID3D12Resource> extMvecTex;        // extW x extH, R16G16_FLOAT
    ComPtr<ID3D12Resource> extColorUpload;
    uint8_t* extColorUploadPtr = nullptr;
    uint32_t extColorRowPitch = 0;
    ComPtr<ID3D12Resource> extDepthUpload;
    uint8_t* extDepthUploadPtr = nullptr;
    uint32_t extDepthRowPitch = 0;
    ComPtr<ID3D12Resource> extMvecCb;
    uint8_t* extMvecCbPtr = nullptr;
    uint32_t extW = 0;
    uint32_t extH = 0;
    bool hasPrevExtVp = false;
    bool prevDepthInverted = false;
    float prevExtVp[16] = {};

    void resetHistory() {
        resetPending = true;
        hasPrevVpD3d = false;
        hasPrevExtVp = false;
        prevDepthInverted = false;
        lastGeneratedCount = 0;
    }

#ifdef REATOON_HAS_DLSS
    NVSDK_NGX_Parameter* fgParams = nullptr;
    NVSDK_NGX_Handle* fgHandle = nullptr;
#endif

    struct FgConvConstants {
        uint32_t dstW, dstH;
        uint32_t srcW, srcH;
        uint32_t depthW, depthH;
        uint32_t modeFlags; // bit0=usePQ, bit1=fillBgOnMiss, bit2=bgGradient
        uint32_t pad0;
        float bgTop[4];
        float bgBot[4];
    };
    static_assert(sizeof(FgConvConstants) == 64, "FgConvConstants must be 16 dwords");

    D3D12_CPU_DESCRIPTOR_HANDLE fgCpu(uint32_t idx) const {
        D3D12_CPU_DESCRIPTOR_HANDLE h = fgDescHeap->GetCPUDescriptorHandleForHeapStart();
        h.ptr += static_cast<SIZE_T>(idx) * fgDescSize;
        return h;
    }

    D3D12_GPU_DESCRIPTOR_HANDLE fgGpu(uint32_t idx) const {
        D3D12_GPU_DESCRIPTOR_HANDLE h = fgDescHeap->GetGPUDescriptorHandleForHeapStart();
        h.ptr += static_cast<UINT64>(idx) * fgDescSize;
        return h;
    }

#ifdef REATOON_HAS_DLSS
    bool init(ID3D12Device* dev, bool ngxInited, const RtxGpuInfo& gpu, const std::string& hintDir) {
        available = false;
        maxMultiplier = 1;
        ngxMultiFrameCountMax = 1;
        resetHistory();

        if (!dev) {
            status = "DLSS Frame Generation unavailable (no DX12 device)";
            return false;
        }
        if (gpu.vendorId != 0x10DEu) {
            status = "DLSS Frame Generation requires an NVIDIA RTX 40/50 GPU";
            return false;
        }
        const bool dllFound = !findDlssFgDllDir(hintDir).empty();
        if (!ngxInited) {
            if (!dllFound) {
                status = "nvngx_dlssg.dll not found (place in plug-ins/2025/)";
            } else if (gpu.dlssFgHwMaxMult <= 1) {
                status = "Requires RTX 40 Series or newer (" + gpu.name + ")";
            } else {
                status = "DLSS Frame Generation unavailable (NGX init failed)";
            }
            return false;
        }

        NVSDK_NGX_Result res = NVSDK_NGX_D3D12_GetCapabilityParameters(&fgParams);
        if (NVSDK_NGX_FAILED(res) || !fgParams) {
            status = "DLSS Frame Generation capability query failed";
            return false;
        }

        int fgSupported = 0;
        int needsDrv = 0;
        int initRes = 0;
        int mfMax = 1;
        fgParams->Get("FrameGeneration.Available", &fgSupported);
        fgParams->Get("FrameGeneration.NeedsUpdatedDriver", &needsDrv);
        fgParams->Get("FrameGeneration.FeatureInitResult", &initRes);
        fgParams->Get("DLSSG.MultiFrameCountMax", &mfMax);

        if (!fgSupported) {
            if (needsDrv) {
                status = "NVIDIA driver update required for DLSS Frame Generation";
            } else if (!dllFound) {
                status = "nvngx_dlssg.dll not found (place in plug-ins/2025/)";
            } else if (gpu.dlssFgHwMaxMult <= 1) {
                status = "Requires RTX 40 Series or newer (" + gpu.name + ")";
            } else {
                char buf[192] = {};
                snprintf(
                    buf, sizeof(buf),
                    "DLSS Frame Generation unavailable - enable Windows HAGS & update driver (init=0x%X)",
                    static_cast<unsigned>(initRes)
                );
                status = buf;
            }
            NVSDK_NGX_D3D12_DestroyParameters(fgParams);
            fgParams = nullptr;
            return false;
        }

        if (mfMax < 1) mfMax = 1;
        if (mfMax > static_cast<int>(kMaxGeneratedFrames)) mfMax = static_cast<int>(kMaxGeneratedFrames);
        ngxMultiFrameCountMax = mfMax;
        maxMultiplier = mfMax + 1;
        available = true;
        char buf[192] = {};
        if (maxMultiplier > 2) {
            snprintf(
                buf, sizeof(buf),
                "NVIDIA DLSS Multi Frame Generation ready (up to %dx on %s)",
                maxMultiplier,
                gpu.name.empty() ? "RTX GPU" : gpu.name.c_str()
            );
        } else {
            snprintf(
                buf, sizeof(buf),
                "NVIDIA DLSS Frame Generation ready (2x on %s)",
                gpu.name.empty() ? "RTX GPU" : gpu.name.c_str()
            );
        }
        status = buf;
        return true;
    }

#endif
    bool ensurePipelines(ID3D12Device* dev, HMODULE hD3d12) {
        if (encodePso && decodePso && convRootSig && extMvecPso && extMvecRootSig && fgDescHeap) return true;
        if (!dev || !hD3d12) return false;

        if (!hD3dCompiler) {
            hD3dCompiler = LoadLibraryW(L"d3dcompiler_47.dll");
            if (!hD3dCompiler) {
                status = "DLSS FG error: d3dcompiler_47.dll missing";
                return false;
            }
        }
        using PFN_D3DCompile = HRESULT(WINAPI*)(
            LPCVOID, SIZE_T, LPCSTR, const D3D_SHADER_MACRO*, ID3DInclude*,
            LPCSTR, LPCSTR, UINT, UINT, ID3DBlob**, ID3DBlob**);
        auto fnCompile = reinterpret_cast<PFN_D3DCompile>(GetProcAddress(hD3dCompiler, "D3DCompile"));
        auto fnSerializeRS = reinterpret_cast<HRESULT(WINAPI*)(const D3D12_VERSIONED_ROOT_SIGNATURE_DESC*, ID3DBlob**, ID3DBlob**)>(
            GetProcAddress(hD3d12, "D3D12SerializeVersionedRootSignature"));
        if (!fnCompile || !fnSerializeRS) return false;

        if (!fgDescHeap) {
            D3D12_DESCRIPTOR_HEAP_DESC hd = {};
            hd.Type = D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV;
            hd.NumDescriptors = 16;
            hd.Flags = D3D12_DESCRIPTOR_HEAP_FLAG_SHADER_VISIBLE;
            if (FAILED(dev->CreateDescriptorHeap(&hd, IID_PPV_ARGS(&fgDescHeap)))) return false;
            fgDescSize = dev->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV);
        }

        if (!convRootSig) {
            D3D12_DESCRIPTOR_RANGE1 rSrv = {};
            rSrv.RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_SRV;
            rSrv.NumDescriptors = 3;
            rSrv.BaseShaderRegister = 0;
            rSrv.Flags = D3D12_DESCRIPTOR_RANGE_FLAG_DATA_VOLATILE;

            D3D12_DESCRIPTOR_RANGE1 rUav = {};
            rUav.RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_UAV;
            rUav.NumDescriptors = 1;
            rUav.BaseShaderRegister = 0;
            rUav.Flags = D3D12_DESCRIPTOR_RANGE_FLAG_DATA_VOLATILE;

            D3D12_ROOT_PARAMETER1 rp[3] = {};
            rp[0].ParameterType = D3D12_ROOT_PARAMETER_TYPE_32BIT_CONSTANTS;
            rp[0].Constants.ShaderRegister = 0;
            rp[0].Constants.RegisterSpace = 0;
            rp[0].Constants.Num32BitValues = 16;
            rp[0].ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;

            rp[1].ParameterType = D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
            rp[1].DescriptorTable.NumDescriptorRanges = 1;
            rp[1].DescriptorTable.pDescriptorRanges = &rSrv;
            rp[1].ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;

            rp[2].ParameterType = D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
            rp[2].DescriptorTable.NumDescriptorRanges = 1;
            rp[2].DescriptorTable.pDescriptorRanges = &rUav;
            rp[2].ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;

            D3D12_VERSIONED_ROOT_SIGNATURE_DESC rsd = {};
            rsd.Version = D3D_ROOT_SIGNATURE_VERSION_1_1;
            rsd.Desc_1_1.NumParameters = 3;
            rsd.Desc_1_1.pParameters = rp;
            ComPtr<ID3DBlob> rsBlob, errBlob;
            if (FAILED(fnSerializeRS(&rsd, &rsBlob, &errBlob))) return false;
            if (FAILED(dev->CreateRootSignature(0, rsBlob->GetBufferPointer(), rsBlob->GetBufferSize(), IID_PPV_ARGS(&convRootSig)))) return false;
        }

        static const char* kEncodeHlsl = R"HLSL(
cbuffer FgConvCB : register(b0) {
    uint gDstW;
    uint gDstH;
    uint gSrcW;
    uint gSrcH;
    uint gDepthW;
    uint gDepthH;
    uint gModeFlags;
    uint gPad0;
    float4 gBgTop;
    float4 gBgBot;
};
Texture2D<float4> gSrcColor : register(t0);
Texture2D<float>  gCompDepth : register(t1);
RWTexture2D<float4> gDstOut : register(u0);

float3 linearToPQ(float3 lin) {
    float3 Y = clamp(lin, 0.0, 100.0) * 0.01;
    float3 Yp = pow(Y, 0.1593017578125);
    float3 num = 0.8359375 + 18.8515625 * Yp;
    float3 den = 1.0 + 18.6875 * Yp;
    return saturate(pow(num / den, 78.84375));
}

float3 linearToSdr(float3 lin) {
    float3 c = max(lin, 0.0);
    float3 t = c / (1.0 + c);
    return saturate(pow(t, 1.0 / 2.2));
}

[numthreads(8, 8, 1)]
void main(uint3 tid : SV_DispatchThreadID) {
    if (tid.x >= gDstW || tid.y >= gDstH) return;
    uint sx = (gSrcW == gDstW) ? tid.x : min((tid.x * gSrcW) / max(gDstW, 1u), gSrcW - 1u);
    uint sy = (gSrcH == gDstH) ? tid.y : min((tid.y * gSrcH) / max(gDstH, 1u), gSrcH - 1u);
    float4 c = gSrcColor.Load(int3(sx, sy, 0));
    float3 rgb = float3(
        (c.r > 0.0 && c.r < 65000.0) ? c.r : 0.0,
        (c.g > 0.0 && c.g < 65000.0) ? c.g : 0.0,
        (c.b > 0.0 && c.b < 65000.0) ? c.b : 0.0
    );
    if ((gModeFlags & 2u) != 0u) {
        uint dx = (gDepthW == gDstW) ? tid.x : min((tid.x * gDepthW) / max(gDstW, 1u), gDepthW - 1u);
        uint dy = (gDepthH == gDstH) ? tid.y : min((tid.y * gDepthH) / max(gDstH, 1u), gDepthH - 1u);
        float d = gCompDepth.Load(int3(dx, dy, 0));
        if (d >= 2.5) {
            float vy = (float(tid.y) + 0.5) / float(max(gDstH, 1u));
            rgb = ((gModeFlags & 4u) != 0u) ? lerp(gBgBot.rgb, gBgTop.rgb, saturate(vy)) : gBgTop.rgb;
        }
    }
    float3 enc = ((gModeFlags & 1u) != 0u) ? linearToPQ(rgb) : linearToSdr(rgb);
    gDstOut[tid.xy] = float4(enc, 1.0);
}
)HLSL";

        static const char* kDecodeHlsl = R"HLSL(
cbuffer FgConvCB : register(b0) {
    uint gDstW;
    uint gDstH;
    uint gSrcW;
    uint gSrcH;
    uint gDepthW;
    uint gDepthH;
    uint gModeFlags;
    uint gPad0;
    float4 gBgTop;
    float4 gBgBot;
};
Texture2D<float4> gSrcEnc : register(t0);
Texture2D<float4> gSrcReal : register(t1);
ByteAddressBuffer gDisableInterp : register(t2);
RWTexture2D<float4> gDstLin : register(u0);

float3 pqToLinear(float3 N) {
    float3 Np = pow(saturate(N), 1.0 / 78.84375);
    float3 num = max(Np - 0.8359375, 0.0);
    float3 den = max(18.8515625 - 18.6875 * Np, 1e-6);
    return pow(num / den, 1.0 / 0.1593017578125) * 100.0;
}

float3 sdrToLinear(float3 e) {
    float3 t = pow(saturate(e), 2.2);
    return t / max(1.0 - t, 1.0 / 256.0);
}

[numthreads(8, 8, 1)]
void main(uint3 tid : SV_DispatchThreadID) {
    if (tid.x >= gDstW || tid.y >= gDstH) return;
    uint dis = gDisableInterp.Load(0);
    float4 c = (dis != 0u) ? gSrcReal.Load(int3(tid.xy, 0)) : gSrcEnc.Load(int3(tid.xy, 0));
    float3 lin = ((gModeFlags & 1u) != 0u) ? pqToLinear(c.rgb) : sdrToLinear(c.rgb);
    gDstLin[tid.xy] = float4(lin, 1.0);
}
)HLSL";

        constexpr UINT kOpt3 = (1u << 15);
        ComPtr<ID3DBlob> encBlob, decBlob, errBlob;
        if (FAILED(fnCompile(kEncodeHlsl, std::strlen(kEncodeHlsl), "fg_encode.hlsl", nullptr, nullptr, "main", "cs_5_0", kOpt3, 0, &encBlob, &errBlob))) {
            return false;
        }
        if (FAILED(fnCompile(kDecodeHlsl, std::strlen(kDecodeHlsl), "fg_decode.hlsl", nullptr, nullptr, "main", "cs_5_0", kOpt3, 0, &decBlob, &errBlob))) {
            return false;
        }

        D3D12_COMPUTE_PIPELINE_STATE_DESC pd = {};
        pd.pRootSignature = convRootSig.Get();
        pd.CS.pShaderBytecode = encBlob->GetBufferPointer();
        pd.CS.BytecodeLength = encBlob->GetBufferSize();
        if (FAILED(dev->CreateComputePipelineState(&pd, IID_PPV_ARGS(&encodePso)))) return false;

        pd.CS.pShaderBytecode = decBlob->GetBufferPointer();
        pd.CS.BytecodeLength = decBlob->GetBufferSize();
        if (FAILED(dev->CreateComputePipelineState(&pd, IID_PPV_ARGS(&decodePso)))) return false;

        if (!extMvecRootSig) {
            D3D12_DESCRIPTOR_RANGE1 rDepthSrv = {};
            rDepthSrv.RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_SRV;
            rDepthSrv.NumDescriptors = 3; // t0=gDepth, t1=gRtxMvec, t2=gRtxCompDepth
            rDepthSrv.BaseShaderRegister = 0;
            rDepthSrv.Flags = D3D12_DESCRIPTOR_RANGE_FLAG_DATA_VOLATILE;

            D3D12_DESCRIPTOR_RANGE1 rMvUav = {};
            rMvUav.RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_UAV;
            rMvUav.NumDescriptors = 1;
            rMvUav.BaseShaderRegister = 0;
            rMvUav.Flags = D3D12_DESCRIPTOR_RANGE_FLAG_DATA_VOLATILE;

            D3D12_ROOT_PARAMETER1 mrp[3] = {};
            mrp[0].ParameterType = D3D12_ROOT_PARAMETER_TYPE_CBV;
            mrp[0].Descriptor.ShaderRegister = 0;
            mrp[0].Descriptor.RegisterSpace = 0;
            mrp[0].ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;

            mrp[1].ParameterType = D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
            mrp[1].DescriptorTable.NumDescriptorRanges = 1;
            mrp[1].DescriptorTable.pDescriptorRanges = &rDepthSrv;
            mrp[1].ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;

            mrp[2].ParameterType = D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
            mrp[2].DescriptorTable.NumDescriptorRanges = 1;
            mrp[2].DescriptorTable.pDescriptorRanges = &rMvUav;
            mrp[2].ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;

            D3D12_VERSIONED_ROOT_SIGNATURE_DESC mrsd = {};
            mrsd.Version = D3D_ROOT_SIGNATURE_VERSION_1_1;
            mrsd.Desc_1_1.NumParameters = 3;
            mrsd.Desc_1_1.pParameters = mrp;
            ComPtr<ID3DBlob> mrsBlob, merrBlob;
            if (FAILED(fnSerializeRS(&mrsd, &mrsBlob, &merrBlob))) return false;
            if (FAILED(dev->CreateRootSignature(0, mrsBlob->GetBufferPointer(), mrsBlob->GetBufferSize(), IID_PPV_ARGS(&extMvecRootSig)))) return false;
        }

        if (!extMvecPso) {
            static const char* kExtMvecHlsl = R"HLSL(
cbuffer ExtMvecCB : register(b0) {
    float4x4 gInvCurVP;
    float4x4 gPrevVP;
    uint gW;
    uint gH;
    uint gHasPrev;
    uint gHasRtxMvec;
    uint gRtxW;
    uint gRtxH;
    uint gPad0;
    uint gPad1;
};
Texture2D<float> gDepth : register(t0);
Texture2D<float2> gRtxMvec : register(t1);
Texture2D<float> gRtxCompDepth : register(t2);
RWTexture2D<float2> gMvec : register(u0);

[numthreads(8, 8, 1)]
void main(uint3 tid : SV_DispatchThreadID) {
    if (tid.x >= gW || tid.y >= gH) return;
    if (gHasPrev == 0u) {
        gMvec[tid.xy] = float2(0.0, 0.0);
        return;
    }
    // Reuse exact RTX per-vertex / per-instance object motion vectors wherever RTX owns the pixel!
    if (gHasRtxMvec != 0u && gRtxW > 0u && gRtxH > 0u) {
        uint rx = (gRtxW == gW) ? tid.x : min((tid.x * gRtxW) / max(gW, 1u), gRtxW - 1u);
        uint ry = (gRtxH == gH) ? tid.y : min((tid.y * gRtxH) / max(gH, 1u), gRtxH - 1u);
        float cd = gRtxCompDepth.Load(int3(rx, ry, 0));
        if (cd < 2.5) {
            float2 rtxMv = gRtxMvec.Load(int3(rx, ry, 0));
            float2 mv = rtxMv * float2(float(gW) / float(gRtxW), float(gH) / float(gRtxH));
            if (any(isnan(mv)) || any(isinf(mv))) mv = float2(0.0, 0.0);
            gMvec[tid.xy] = mv;
            return;
        }
    }
    float2 uv = (float2(tid.xy) + 0.5) / float2(max(gW, 1u), max(gH, 1u));
    float2 curNdc = uv * 2.0 - 1.0;
    float d = gDepth.Load(int3(tid.xy, 0));
    float3 worldPt;
    if (d >= 0.99999) {
        // Numerically stable infinite-distance point along camera ray (avoids farClipPlane FP32 cancellation)
        float4 pNear = mul(gInvCurVP, float4(curNdc, -1.0, 1.0));
        float4 pMid  = mul(gInvCurVP, float4(curNdc,  0.0, 1.0));
        float3 o = pNear.xyz / (abs(pNear.w) > 1e-6 ? pNear.w : 1.0);
        float3 m = pMid.xyz  / (abs(pMid.w)  > 1e-6 ? pMid.w  : 1.0);
        float3 dir = m - o;
        float len = length(dir);
        dir = (len > 1e-6) ? (dir / len) : float3(0.0, 0.0, -1.0);
        worldPt = o + dir * 100000.0;
    } else {
        float ndcZ = clamp(d, 0.0, 0.9999) * 2.0 - 1.0;
        float4 wPos = mul(gInvCurVP, float4(curNdc, ndcZ, 1.0));
        float invW = (abs(wPos.w) > 1e-6) ? (1.0 / wPos.w) : 1.0;
        worldPt = wPos.xyz * invW;
    }
    float4 prevClip = mul(gPrevVP, float4(worldPt, 1.0));
    if (abs(prevClip.w) <= 1e-6) {
        gMvec[tid.xy] = float2(0.0, 0.0);
        return;
    }
    float2 prevNdc = prevClip.xy / prevClip.w;
    float2 mv = (prevNdc - curNdc) * 0.5 * float2(float(gW), float(gH));
    if (any(isnan(mv)) || any(isinf(mv))) mv = float2(0.0, 0.0);
    gMvec[tid.xy] = mv;
}
)HLSL";
            ComPtr<ID3DBlob> mvBlob, mvErr;
            if (FAILED(fnCompile(kExtMvecHlsl, std::strlen(kExtMvecHlsl), "fg_ext_mvec.hlsl", nullptr, nullptr, "main", "cs_5_0", kOpt3, 0, &mvBlob, &mvErr))) {
                return false;
            }
            D3D12_COMPUTE_PIPELINE_STATE_DESC mpd = {};
            mpd.pRootSignature = extMvecRootSig.Get();
            mpd.CS.pShaderBytecode = mvBlob->GetBufferPointer();
            mpd.CS.BytecodeLength = mvBlob->GetBufferSize();
            if (FAILED(dev->CreateComputePipelineState(&mpd, IID_PPV_ARGS(&extMvecPso)))) return false;
        }

        return true;
    }

    void releaseExternalResources() {
        if (extColorUpload && extColorUploadPtr) {
            D3D12_RANGE wr = { 0, 0 };
            extColorUpload->Unmap(0, &wr);
            extColorUploadPtr = nullptr;
        }
        if (extDepthUpload && extDepthUploadPtr) {
            D3D12_RANGE wr = { 0, 0 };
            extDepthUpload->Unmap(0, &wr);
            extDepthUploadPtr = nullptr;
        }
        if (extMvecCb && extMvecCbPtr) {
            D3D12_RANGE wr = { 0, 0 };
            extMvecCb->Unmap(0, &wr);
            extMvecCbPtr = nullptr;
        }
        extColorUpload.Reset();
        extDepthUpload.Reset();
        extMvecCb.Reset();
        extColorTex.Reset();
        extDepthTex.Reset();
        extMvecTex.Reset();
        extColorRowPitch = extDepthRowPitch = 0;
        extW = extH = 0;
        hasPrevExtVp = false;
    }

    bool ensureExternalMvecResources(ID3D12Device* dev, uint32_t w, uint32_t h) {
        if (extMvecTex && extMvecCb && extMvecCbPtr && extW == w && extH == h) {
            return true;
        }
        releaseExternalResources();
        auto hpDef = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
        auto hpUp = makeHeapProps(D3D12_HEAP_TYPE_UPLOAD);
        D3D12_RESOURCE_DESC td = {};
        td.Dimension = D3D12_RESOURCE_DIMENSION_TEXTURE2D;
        td.Width = w;
        td.Height = h;
        td.DepthOrArraySize = 1;
        td.MipLevels = 1;
        td.Format = DXGI_FORMAT_R16G16_FLOAT;
        td.SampleDesc.Count = 1;
        td.Flags = D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS;
        if (FAILED(dev->CreateCommittedResource(
                &hpDef, D3D12_HEAP_FLAG_NONE, &td,
                D3D12_RESOURCE_STATE_UNORDERED_ACCESS, nullptr, IID_PPV_ARGS(&extMvecTex)))) {
            releaseExternalResources();
            return false;
        }
        auto rdCb = makeBufferDesc(256u);
        if (FAILED(dev->CreateCommittedResource(&hpUp, D3D12_HEAP_FLAG_NONE, &rdCb, D3D12_RESOURCE_STATE_GENERIC_READ, nullptr, IID_PPV_ARGS(&extMvecCb)))) {
            releaseExternalResources();
            return false;
        }
        D3D12_RANGE z = { 0, 0 };
        if (FAILED(extMvecCb->Map(0, &z, reinterpret_cast<void**>(&extMvecCbPtr)))) {
            releaseExternalResources();
            return false;
        }
        D3D12_UNORDERED_ACCESS_VIEW_DESC uavMv = {};
        uavMv.Format = DXGI_FORMAT_R16G16_FLOAT;
        uavMv.ViewDimension = D3D12_UAV_DIMENSION_TEXTURE2D;
        dev->CreateUnorderedAccessView(extMvecTex.Get(), nullptr, &uavMv, fgCpu(11));
        // Write valid null SRVs for optional RTX mvec/compDepth slots 9, 10
        D3D12_SHADER_RESOURCE_VIEW_DESC srvNullMv = {};
        srvNullMv.Format = DXGI_FORMAT_R16G16_FLOAT;
        srvNullMv.ViewDimension = D3D12_SRV_DIMENSION_TEXTURE2D;
        srvNullMv.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        srvNullMv.Texture2D.MipLevels = 1;
        dev->CreateShaderResourceView(nullptr, &srvNullMv, fgCpu(9));
        D3D12_SHADER_RESOURCE_VIEW_DESC srvNullCd = {};
        srvNullCd.Format = DXGI_FORMAT_R32_FLOAT;
        srvNullCd.ViewDimension = D3D12_SRV_DIMENSION_TEXTURE2D;
        srvNullCd.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        srvNullCd.Texture2D.MipLevels = 1;
        dev->CreateShaderResourceView(nullptr, &srvNullCd, fgCpu(10));
        extW = w;
        extH = h;
        hasPrevExtVp = false;
        return true;
    }

    bool ensureExternalResources(ID3D12Device* dev, uint32_t w, uint32_t h) {
        if (extColorTex && extDepthTex && extMvecTex && extColorUpload && extDepthUpload && extMvecCb &&
            extW == w && extH == h) {
            return true;
        }
        if (!ensureExternalMvecResources(dev, w, h)) return false;
        auto hpDef = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
        auto hpUp = makeHeapProps(D3D12_HEAP_TYPE_UPLOAD);
        auto makeTex = [&](DXGI_FORMAT fmt, ComPtr<ID3D12Resource>& out) -> bool {
            D3D12_RESOURCE_DESC td = {};
            td.Dimension = D3D12_RESOURCE_DIMENSION_TEXTURE2D;
            td.Width = w;
            td.Height = h;
            td.DepthOrArraySize = 1;
            td.MipLevels = 1;
            td.Format = fmt;
            td.SampleDesc.Count = 1;
            td.Flags = D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS;
            return SUCCEEDED(dev->CreateCommittedResource(
                &hpDef, D3D12_HEAP_FLAG_NONE, &td,
                D3D12_RESOURCE_STATE_UNORDERED_ACCESS, nullptr, IID_PPV_ARGS(&out)));
        };
        if (!makeTex(DXGI_FORMAT_R16G16B16A16_FLOAT, extColorTex) ||
            !makeTex(DXGI_FORMAT_R32_FLOAT, extDepthTex)) {
            releaseExternalResources();
            return false;
        }
        extColorRowPitch = static_cast<uint32_t>(alignUp(static_cast<uint64_t>(w) * 8u, D3D12_TEXTURE_DATA_PITCH_ALIGNMENT));
        extDepthRowPitch = static_cast<uint32_t>(alignUp(static_cast<uint64_t>(w) * 4u, D3D12_TEXTURE_DATA_PITCH_ALIGNMENT));
        auto rdColUp = makeBufferDesc(static_cast<uint64_t>(extColorRowPitch) * h);
        auto rdDepUp = makeBufferDesc(static_cast<uint64_t>(extDepthRowPitch) * h);
        if (FAILED(dev->CreateCommittedResource(&hpUp, D3D12_HEAP_FLAG_NONE, &rdColUp, D3D12_RESOURCE_STATE_GENERIC_READ, nullptr, IID_PPV_ARGS(&extColorUpload))) ||
            FAILED(dev->CreateCommittedResource(&hpUp, D3D12_HEAP_FLAG_NONE, &rdDepUp, D3D12_RESOURCE_STATE_GENERIC_READ, nullptr, IID_PPV_ARGS(&extDepthUpload)))) {
            releaseExternalResources();
            return false;
        }
        D3D12_RANGE z = { 0, 0 };
        if (FAILED(extColorUpload->Map(0, &z, reinterpret_cast<void**>(&extColorUploadPtr))) ||
            FAILED(extDepthUpload->Map(0, &z, reinterpret_cast<void**>(&extDepthUploadPtr)))) {
            releaseExternalResources();
            return false;
        }
        D3D12_SHADER_RESOURCE_VIEW_DESC srvD = {};
        srvD.Format = DXGI_FORMAT_R32_FLOAT;
        srvD.ViewDimension = D3D12_SRV_DIMENSION_TEXTURE2D;
        srvD.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        srvD.Texture2D.MipLevels = 1;
        dev->CreateShaderResourceView(extDepthTex.Get(), &srvD, fgCpu(8));
        return true;
    }

#ifdef REATOON_HAS_DLSS
    void releaseFeature() {
        if (fgHandle) {
            NVSDK_NGX_D3D12_ReleaseFeature(fgHandle);
            fgHandle = nullptr;
        }
        if (disableInterpRb && disableInterpRbPtr) {
            D3D12_RANGE wr = { 0, 0 };
            disableInterpRb->Unmap(0, &wr);
            disableInterpRbPtr = nullptr;
        }
        for (uint32_t i = 0; i < kMaxGeneratedFrames; ++i) {
            if (genReadback[i] && genReadbackPtr[i]) {
                D3D12_RANGE wr = { 0, 0 };
                genReadback[i]->Unmap(0, &wr);
                genReadbackPtr[i] = nullptr;
            }
            genReadback[i].Reset();
        }
        backbufferTex.Reset();
        outputRealTex.Reset();
        outputInterpTex.Reset();
        decodedTex.Reset();
        disableInterpBuf.Reset();
        disableInterpRb.Reset();
        releaseExternalResources();
        curDisplayW = curDisplayH = curRenderW = curRenderH = 0;
        curDynRes = false;
        genRowPitch = 0;
        resetHistory();
    }

    bool ensureFeature(
        ID3D12Device* dev,
        HMODULE hD3d12,
        ID3D12CommandAllocator* alloc,
        ID3D12GraphicsCommandList* cmdList,
        ID3D12CommandQueue* queue,
        const std::function<void()>& waitFn,
        uint32_t rw, uint32_t rh, uint32_t dw, uint32_t dh
    ) {
        if (!available || !fgParams || !dev || dw < 64u || dh < 64u) return false;
        const bool dynRes = (rw != dw || rh != dh);
        if (fgHandle && backbufferTex && outputInterpTex && decodedTex &&
            curDisplayW == dw && curDisplayH == dh &&
            curRenderW == rw && curRenderH == rh &&
            curDynRes == dynRes) {
            return true;
        }
        if (!ensurePipelines(dev, hD3d12)) return false;

        waitFn();
        releaseFeature();

        auto tryCreate = [&](DXGI_FORMAT fmt) -> bool {
            alloc->Reset();
            cmdList->Reset(alloc, nullptr);
            fgParams->Set(NVSDK_NGX_Parameter_CreationNodeMask, static_cast<unsigned int>(1u));
            fgParams->Set(NVSDK_NGX_Parameter_VisibilityNodeMask, static_cast<unsigned int>(1u));
            fgParams->Set(NVSDK_NGX_Parameter_Width, static_cast<unsigned int>(dw));
            fgParams->Set(NVSDK_NGX_Parameter_Height, static_cast<unsigned int>(dh));
            fgParams->Set("DLSSG.Width", static_cast<unsigned int>(dw));
            fgParams->Set("DLSSG.Height", static_cast<unsigned int>(dh));
            fgParams->Set("DLSSG.BackbufferFormat", static_cast<unsigned int>(fmt));
            fgParams->Set("DLSSG.InternalWidth", static_cast<unsigned int>(rw));
            fgParams->Set("DLSSG.InternalHeight", static_cast<unsigned int>(rh));
            fgParams->Set("DLSSG.DynamicResolution", static_cast<unsigned int>(dynRes ? 1u : 0u));

            NVSDK_NGX_Result r = NVSDK_NGX_D3D12_CreateFeature(
                cmdList,
                static_cast<NVSDK_NGX_Feature>(11), // NVSDK_NGX_Feature_FrameGeneration
                fgParams,
                &fgHandle
            );
            cmdList->Close();
            if (NVSDK_NGX_FAILED(r) || !fgHandle) {
                fgHandle = nullptr;
                return false;
            }
            ID3D12CommandList* lists[] = { cmdList };
            queue->ExecuteCommandLists(1, lists);
            waitFn();
            return true;
        };

        if (tryCreate(DXGI_FORMAT_R10G10B10A2_UNORM)) {
            bbFormat = DXGI_FORMAT_R10G10B10A2_UNORM;
            usePqHdr = true;
        } else if (tryCreate(DXGI_FORMAT_R8G8B8A8_UNORM)) {
            bbFormat = DXGI_FORMAT_R8G8B8A8_UNORM;
            usePqHdr = false;
        } else {
            releaseFeature();
            return false;
        }

        auto hpDef = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
        auto makeTex2D = [&](DXGI_FORMAT fmt, ComPtr<ID3D12Resource>& out) -> bool {
            D3D12_RESOURCE_DESC td = {};
            td.Dimension = D3D12_RESOURCE_DIMENSION_TEXTURE2D;
            td.Width = dw;
            td.Height = dh;
            td.DepthOrArraySize = 1;
            td.MipLevels = 1;
            td.Format = fmt;
            td.SampleDesc.Count = 1;
            td.Flags = D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS;
            return SUCCEEDED(dev->CreateCommittedResource(
                &hpDef, D3D12_HEAP_FLAG_NONE, &td,
                D3D12_RESOURCE_STATE_UNORDERED_ACCESS, nullptr, IID_PPV_ARGS(&out)));
        };

        if (!makeTex2D(bbFormat, backbufferTex) ||
            !makeTex2D(bbFormat, outputRealTex) ||
            !makeTex2D(bbFormat, outputInterpTex) ||
            !makeTex2D(DXGI_FORMAT_R16G16B16A16_FLOAT, decodedTex)) {
            releaseFeature();
            return false;
        }

        auto rdDis = makeBufferDesc(256, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
        if (FAILED(dev->CreateCommittedResource(
                &hpDef, D3D12_HEAP_FLAG_NONE, &rdDis,
                D3D12_RESOURCE_STATE_UNORDERED_ACCESS, nullptr, IID_PPV_ARGS(&disableInterpBuf)))) {
            releaseFeature();
            return false;
        }
        auto hpRb = makeHeapProps(D3D12_HEAP_TYPE_READBACK);
        auto rdDisRb = makeBufferDesc(256);
        if (FAILED(dev->CreateCommittedResource(
                &hpRb, D3D12_HEAP_FLAG_NONE, &rdDisRb,
                D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&disableInterpRb)))) {
            releaseFeature();
            return false;
        }
        disableInterpRb->Map(0, nullptr, reinterpret_cast<void**>(&disableInterpRbPtr));

        genRowPitch = static_cast<uint32_t>(alignUp(static_cast<uint64_t>(dw) * 8u, D3D12_TEXTURE_DATA_PITCH_ALIGNMENT));

        // Write static descriptors for FG internal textures:
        //   0..2 = encode SRVs (t0=colorSrc, t1=compDepth, t2=null raw buffer)
        //   3..5 = decode SRVs (t0=outputInterpTex, t1=backbufferTex fallback, t2=disableInterpBuf)
        //   6    = encode UAV (backbufferTex)
        //   7    = decode UAV (decodedTex)
        //   8..9 = extMvec SRV (depth) / UAV (extMvecTex)
        D3D12_SHADER_RESOURCE_VIEW_DESC srvNullBuf = {};
        srvNullBuf.Format = DXGI_FORMAT_R32_TYPELESS;
        srvNullBuf.ViewDimension = D3D12_SRV_DIMENSION_BUFFER;
        srvNullBuf.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        srvNullBuf.Buffer.FirstElement = 0;
        srvNullBuf.Buffer.NumElements = 1;
        srvNullBuf.Buffer.Flags = D3D12_BUFFER_SRV_FLAG_RAW;
        dev->CreateShaderResourceView(nullptr, &srvNullBuf, fgCpu(2));

        D3D12_SHADER_RESOURCE_VIEW_DESC srvInterp = {};
        srvInterp.Format = bbFormat;
        srvInterp.ViewDimension = D3D12_SRV_DIMENSION_TEXTURE2D;
        srvInterp.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        srvInterp.Texture2D.MipLevels = 1;
        dev->CreateShaderResourceView(outputInterpTex.Get(), &srvInterp, fgCpu(3));
        dev->CreateShaderResourceView(backbufferTex.Get(), &srvInterp, fgCpu(4));

        D3D12_SHADER_RESOURCE_VIEW_DESC srvDis = {};
        srvDis.Format = DXGI_FORMAT_R32_TYPELESS;
        srvDis.ViewDimension = D3D12_SRV_DIMENSION_BUFFER;
        srvDis.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        srvDis.Buffer.FirstElement = 0;
        srvDis.Buffer.NumElements = 64;
        srvDis.Buffer.Flags = D3D12_BUFFER_SRV_FLAG_RAW;
        dev->CreateShaderResourceView(disableInterpBuf.Get(), &srvDis, fgCpu(5));

        D3D12_UNORDERED_ACCESS_VIEW_DESC uavBb = {};
        uavBb.Format = bbFormat;
        uavBb.ViewDimension = D3D12_UAV_DIMENSION_TEXTURE2D;
        dev->CreateUnorderedAccessView(backbufferTex.Get(), nullptr, &uavBb, fgCpu(6));

        D3D12_UNORDERED_ACCESS_VIEW_DESC uavDec = {};
        uavDec.Format = DXGI_FORMAT_R16G16B16A16_FLOAT;
        uavDec.ViewDimension = D3D12_UAV_DIMENSION_TEXTURE2D;
        dev->CreateUnorderedAccessView(decodedTex.Get(), nullptr, &uavDec, fgCpu(7));

        curDisplayW = dw;
        curDisplayH = dh;
        curRenderW = rw;
        curRenderH = rh;
        curDynRes = dynRes;
        resetHistory();
        return true;
    }

    bool ensureCpuReadbacks(ID3D12Device* dev, uint32_t dw, uint32_t dh, uint32_t numNeeded) {
        if (!dev || numNeeded == 0u || numNeeded > kMaxGeneratedFrames) return false;
        if (genReadback[numNeeded - 1u] && genReadbackPtr[numNeeded - 1u]) return true;
        auto hpRb = makeHeapProps(D3D12_HEAP_TYPE_READBACK);
        genRowPitch = static_cast<uint32_t>(alignUp(static_cast<uint64_t>(dw) * 8u, D3D12_TEXTURE_DATA_PITCH_ALIGNMENT));
        auto rdRb = makeBufferDesc(static_cast<uint64_t>(genRowPitch) * dh);
        for (uint32_t i = 0; i < numNeeded; ++i) {
            if (!genReadback[i]) {
                if (FAILED(dev->CreateCommittedResource(
                        &hpRb, D3D12_HEAP_FLAG_NONE, &rdRb,
                        D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&genReadback[i])))) {
                    return false;
                }
            }
            if (!genReadbackPtr[i]) {
                if (FAILED(genReadback[i]->Map(0, nullptr, reinterpret_cast<void**>(&genReadbackPtr[i])))) {
                    return false;
                }
            }
        }
        return true;
    }

    // All input textures must be in D3D12_RESOURCE_STATE_UNORDERED_ACCESS on entry,
    // and are restored to D3D12_RESOURCE_STATE_UNORDERED_ACCESS on exit.
    bool evaluateMultiFrame(
        ID3D12Device* dev,
        ID3D12CommandAllocator* alloc,
        ID3D12GraphicsCommandList* cmdList,
        ID3D12CommandQueue* queue,
        const std::function<void()>& waitFn,
        ID3D12Resource* colorSrcTex,
        uint32_t srcW, uint32_t srcH,
        ID3D12Resource* compDepthTex,
        ID3D12Resource* ndcDepthTex,
        ID3D12Resource* motionVecTex,
        uint32_t rw, uint32_t rh,
        uint32_t dw, uint32_t dh,
        const RtxFrameParams& params,
        float jitterX, float jitterY,
        uint32_t requestedMult,
        bool forceReset,
        bool depthInverted = true
    ) {
        lastGeneratedCount = 0;
        if (!available || !fgHandle || !fgParams || !colorSrcTex || !ndcDepthTex || !motionVecTex || !compDepthTex) {
            return false;
        }
        const uint32_t clampedMult = static_cast<uint32_t>(std::clamp<int>(
            static_cast<int>(requestedMult), 2, std::max(maxMultiplier, 2)));
        const uint32_t numGenWanted = std::min(clampedMult - 1u, kMaxGeneratedFrames);
        if (!ensureCpuReadbacks(dev, dw, dh, numGenWanted)) return false;

        // Bind per-frame dynamic SRVs into slots 0, 1
        D3D12_SHADER_RESOURCE_VIEW_DESC srvColor = {};
        srvColor.Format = DXGI_FORMAT_R16G16B16A16_FLOAT;
        srvColor.ViewDimension = D3D12_SRV_DIMENSION_TEXTURE2D;
        srvColor.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        srvColor.Texture2D.MipLevels = 1;
        dev->CreateShaderResourceView(colorSrcTex, &srvColor, fgCpu(0));

        D3D12_SHADER_RESOURCE_VIEW_DESC srvDepth = {};
        srvDepth.Format = DXGI_FORMAT_R32_FLOAT;
        srvDepth.ViewDimension = D3D12_SRV_DIMENSION_TEXTURE2D;
        srvDepth.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        srvDepth.Texture2D.MipLevels = 1;
        dev->CreateShaderResourceView(compDepthTex, &srvDepth, fgCpu(1));

        // Build row-major D3D12 clip-space matrices in double precision for numerical stability across large far clip planes
        float viewToClip[16] = {};
        float clipToView[16] = {};
        float clipToLens[16] = {
            1, 0, 0, 0,
            0, 1, 0, 0,
            0, 0, 1, 0,
            0, 0, 0, 1
        };
        double curVpD3d[16] = {};
        double invCurVpD3d[16] = {};
        float clipToPrevClip[16] = {
            1, 0, 0, 0,
            0, 1, 0, 0,
            0, 0, 1, 0,
            0, 0, 0, 1
        };
        float prevClipToClip[16] = {
            1, 0, 0, 0,
            0, 1, 0, 0,
            0, 0, 1, 0,
            0, 0, 0, 1
        };

        bool matricesOk = false;
        if (params.hasViewProjMatrices) {
            double viewD[16], projD[16], invProjD[16];
            for (int i = 0; i < 16; ++i) {
                viewD[i] = static_cast<double>(params.viewMatrix[i]);
                projD[i] = static_cast<double>(params.projMatrix[i]);
                viewToClip[i] = params.projMatrix[i];
            }
            mul4x4d(viewD, projD, curVpD3d);
            bool invProjOk = invert4x4d(projD, invProjD);
            bool invVpOk = invert4x4d(curVpD3d, invCurVpD3d);
            if (invProjOk && invVpOk) {
                for (int i = 0; i < 16; ++i) clipToView[i] = static_cast<float>(invProjD[i]);
                matricesOk = true;
                if (hasPrevVpD3d && prevDepthInverted == depthInverted) {
                    double c2pD[16], p2cD[16];
                    mul4x4d(invCurVpD3d, prevVpD3d, c2pD);
                    if (invert4x4d(c2pD, p2cD)) {
                        for (int i = 0; i < 16; ++i) {
                            clipToPrevClip[i] = static_cast<float>(c2pD[i]);
                            prevClipToClip[i] = static_cast<float>(p2cD[i]);
                        }
                    } else {
                        matricesOk = false;
                    }
                }
            }
        }
        const bool doReset = forceReset || resetPending || !hasPrevVpD3d || (prevDepthInverted != depthInverted) || !matricesOk;

        ++backbufferFrameId;

        FgConvConstants convCb = {};
        convCb.dstW = dw;
        convCb.dstH = dh;
        convCb.srcW = srcW;
        convCb.srcH = srcH;
        convCb.depthW = rw;
        convCb.depthH = rh;
        convCb.modeFlags = (usePqHdr ? 1u : 0u)
                         | (params.fgFillBgOnMiss ? 2u : 0u)
                         | (params.fgBgGradient ? 4u : 0u);
        convCb.bgTop[0] = params.fgBgTop[0]; convCb.bgTop[1] = params.fgBgTop[1]; convCb.bgTop[2] = params.fgBgTop[2]; convCb.bgTop[3] = 1.0f;
        convCb.bgBot[0] = params.fgBgBot[0]; convCb.bgBot[1] = params.fgBgBot[1]; convCb.bgBot[2] = params.fgBgBot[2]; convCb.bgBot[3] = 1.0f;

        alloc->Reset();
        cmdList->Reset(alloc, nullptr);

        D3D12_RESOURCE_BARRIER bIn[4] = {
            makeTransition(colorSrcTex, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
            makeTransition(compDepthTex, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
            makeTransition(ndcDepthTex, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
            makeTransition(motionVecTex, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE)
        };
        cmdList->ResourceBarrier(4, bIn);

        // 1. Encode RGBA16F linear -> R10G10B10A2 ST.2084 PQ (or RGBA8 SDR) backbuffer
        ID3D12DescriptorHeap* heaps[] = { fgDescHeap.Get() };
        cmdList->SetDescriptorHeaps(1, heaps);
        cmdList->SetComputeRootSignature(convRootSig.Get());
        cmdList->SetPipelineState(encodePso.Get());
        cmdList->SetComputeRoot32BitConstants(0, 16, &convCb, 0);
        cmdList->SetComputeRootDescriptorTable(1, fgGpu(0));
        cmdList->SetComputeRootDescriptorTable(2, fgGpu(6));
        const uint32_t gx = (dw + 7u) / 8u;
        const uint32_t gy = (dh + 7u) / 8u;
        cmdList->Dispatch(gx, gy, 1);

        auto bBbToSrv = makeTransition(backbufferTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        cmdList->ResourceBarrier(1, &bBbToSrv);

        // 2. Populate NGX DLSS-G evaluation parameters (shared across 1..K multi-frame calls)
        fgParams->Set("DLSSG.Backbuffer", backbufferTex.Get());
        fgParams->Set("DLSSG.Depth", ndcDepthTex);
        fgParams->Set("DLSSG.MVecs", motionVecTex);
        fgParams->Set("DLSSG.HUDLess", static_cast<ID3D12Resource*>(nullptr));
        fgParams->Set("DLSSG.UI", static_cast<ID3D12Resource*>(nullptr));
        fgParams->Set("DLSSG.UIAlpha", static_cast<ID3D12Resource*>(nullptr));
        fgParams->Set("DLSSG.BidirectionalDistortionField", static_cast<ID3D12Resource*>(nullptr));
        fgParams->Set("DLSSG.OutputInterpolated", outputInterpTex.Get());
        fgParams->Set("DLSSG.OutputReal", outputRealTex.Get());
        fgParams->Set("DLSSG.OutputDisableInterpolation", disableInterpBuf.Get());
        fgParams->Set("DLSSG.BackbufferFrameID", static_cast<unsigned long long>(backbufferFrameId));

        fgParams->Set("DLSSG.CameraViewToClip", static_cast<void*>(viewToClip));
        fgParams->Set("DLSSG.ClipToCameraView", static_cast<void*>(clipToView));
        fgParams->Set("DLSSG.ClipToLensClip", static_cast<void*>(clipToLens));
        fgParams->Set("DLSSG.ClipToPrevClip", static_cast<void*>(clipToPrevClip));
        fgParams->Set("DLSSG.PrevClipToClip", static_cast<void*>(prevClipToClip));

        fgParams->Set("DLSSG.JitterOffsetX", jitterX);
        fgParams->Set("DLSSG.JitterOffsetY", jitterY);
        fgParams->Set("DLSSG.MvecScaleX", 1.0f / static_cast<float>(std::max(rw, 1u)));
        fgParams->Set("DLSSG.MvecScaleY", 1.0f / static_cast<float>(std::max(rh, 1u)));
        fgParams->Set("DLSSG.CameraPinholeOffsetX", 0.0f);
        fgParams->Set("DLSSG.CameraPinholeOffsetY", 0.0f);

        fgParams->Set("DLSSG.CameraPosX", params.camPos[0]);
        fgParams->Set("DLSSG.CameraPosY", params.camPos[1]);
        fgParams->Set("DLSSG.CameraPosZ", params.camPos[2]);
        // Match D3D12 flipped-Y projection in fp.projMatrix
        fgParams->Set("DLSSG.CameraUpX", -params.camUp[0]);
        fgParams->Set("DLSSG.CameraUpY", -params.camUp[1]);
        fgParams->Set("DLSSG.CameraUpZ", -params.camUp[2]);
        fgParams->Set("DLSSG.CameraRightX", params.camRight[0]);
        fgParams->Set("DLSSG.CameraRightY", params.camRight[1]);
        fgParams->Set("DLSSG.CameraRightZ", params.camRight[2]);
        fgParams->Set("DLSSG.CameraFwdX", params.camFwd[0]);
        fgParams->Set("DLSSG.CameraFwdY", params.camFwd[1]);
        fgParams->Set("DLSSG.CameraFwdZ", params.camFwd[2]);

        fgParams->Set("DLSSG.CameraNear", std::max(params.camNear, 1e-4f));
        fgParams->Set("DLSSG.CameraFar", std::max(params.camFar, params.camNear + 1.0f));
        fgParams->Set("DLSSG.CameraFOV", std::clamp(params.camFovY, 0.05f, 3.0f));
        fgParams->Set("DLSSG.CameraAspectRatio", static_cast<float>(dw) / static_cast<float>(std::max(dh, 1u)));

        fgParams->Set("DLSSG.ColorBuffersHDR", static_cast<unsigned int>(usePqHdr ? 1u : 0u));
        fgParams->Set("DLSSG.DepthInverted", static_cast<unsigned int>(depthInverted ? 1u : 0u));
        fgParams->Set("DLSSG.CameraMotionIncluded", static_cast<unsigned int>(1u));
        fgParams->Set("DLSSG.AutomodeOverrideReset", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.NotRenderingGameFrames", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.OrthoProjection", static_cast<unsigned int>(params.camIsOrtho ? 1u : 0u));
        fgParams->Set("DLSSG.MvecInvalidValue", 0.0f);
        fgParams->Set("DLSSG.MvecDilated", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.MvecJittered", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.MenuDetectionEnabled", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.MinRelativeLinearDepthObjectSeparation", 40.0f);

        fgParams->Set("DLSSG.BackbufferSubrectBaseX", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.BackbufferSubrectBaseY", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.BackbufferSubrectWidth", static_cast<unsigned int>(dw));
        fgParams->Set("DLSSG.BackbufferSubrectHeight", static_cast<unsigned int>(dh));
        fgParams->Set("DLSSG.MVecsSubrectBaseX", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.MVecsSubrectBaseY", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.MVecsSubrectWidth", static_cast<unsigned int>(rw));
        fgParams->Set("DLSSG.MVecsSubrectHeight", static_cast<unsigned int>(rh));
        fgParams->Set("DLSSG.DepthSubrectBaseX", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.DepthSubrectBaseY", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.DepthSubrectWidth", static_cast<unsigned int>(rw));
        fgParams->Set("DLSSG.DepthSubrectHeight", static_cast<unsigned int>(rh));
        fgParams->Set("DLSSG.HUDLessSubrectBaseX", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.HUDLessSubrectBaseY", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.HUDLessSubrectWidth", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.HUDLessSubrectHeight", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.UISubrectBaseX", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.UISubrectBaseY", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.UISubrectWidth", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.UISubrectHeight", static_cast<unsigned int>(0u));

        // 3. Evaluate DLSS-G for each intermediate frame idx = 1 .. K (or 1 history-priming call on reset)
        auto tFgStart = std::chrono::steady_clock::now();
        const uint32_t evalLoops = doReset ? 1u : numGenWanted;
        bool evalOk = true;
        NVSDK_NGX_Result lastEr = NVSDK_NGX_Result_Success;
        for (uint32_t idx = 1u; idx <= evalLoops; ++idx) {
            fgParams->Set("DLSSG.MultiFrameCount", static_cast<unsigned int>(doReset ? 1u : numGenWanted));
            fgParams->Set("DLSSG.MultiFrameIndex", static_cast<unsigned int>(idx));
            fgParams->Set("DLSSG.Reset", static_cast<unsigned int>(doReset ? 1u : 0u));

            NVSDK_NGX_Result er = NVSDK_NGX_D3D12_EvaluateFeature(cmdList, fgHandle, fgParams, nullptr);
            lastEr = er;
            if (NVSDK_NGX_FAILED(er)) {
                evalOk = false;
                break;
            }

            if (!doReset) {
                if (idx == 1u) {
                    auto bDisToSrc = makeTransition(disableInterpBuf.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE);
                    cmdList->ResourceBarrier(1, &bDisToSrc);
                    cmdList->CopyBufferRegion(disableInterpRb.Get(), 0, disableInterpBuf.Get(), 0, 4);
                    auto bDisToSrv = makeTransition(disableInterpBuf.Get(), D3D12_RESOURCE_STATE_COPY_SOURCE, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
                    cmdList->ResourceBarrier(1, &bDisToSrv);
                } else {
                    auto bDisToSrv = makeTransition(disableInterpBuf.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
                    cmdList->ResourceBarrier(1, &bDisToSrv);
                }
                auto bInterpToSrv = makeTransition(outputInterpTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
                cmdList->ResourceBarrier(1, &bInterpToSrv);

                // Re-bind descriptor heap, root sig, and decode PSO (NGX alters D3D12 command list state!)
                cmdList->SetDescriptorHeaps(1, heaps);
                cmdList->SetComputeRootSignature(convRootSig.Get());
                cmdList->SetPipelineState(decodePso.Get());
                cmdList->SetComputeRoot32BitConstants(0, 16, &convCb, 0);
                cmdList->SetComputeRootDescriptorTable(1, fgGpu(3));
                cmdList->SetComputeRootDescriptorTable(2, fgGpu(7));
                cmdList->Dispatch(gx, gy, 1);

                D3D12_RESOURCE_BARRIER bAfterDec[3] = {
                    makeTransition(decodedTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE),
                    makeTransition(outputInterpTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS),
                    makeTransition(disableInterpBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS)
                };
                cmdList->ResourceBarrier(3, bAfterDec);

                D3D12_TEXTURE_COPY_LOCATION srcLoc = {};
                srcLoc.pResource = decodedTex.Get();
                srcLoc.Type = D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX;
                D3D12_TEXTURE_COPY_LOCATION dstLoc = {};
                dstLoc.pResource = genReadback[idx - 1u].Get();
                dstLoc.Type = D3D12_TEXTURE_COPY_TYPE_PLACED_FOOTPRINT;
                dstLoc.PlacedFootprint.Footprint.Format = DXGI_FORMAT_R16G16B16A16_FLOAT;
                dstLoc.PlacedFootprint.Footprint.Width = dw;
                dstLoc.PlacedFootprint.Footprint.Height = dh;
                dstLoc.PlacedFootprint.Footprint.Depth = 1;
                dstLoc.PlacedFootprint.Footprint.RowPitch = genRowPitch;
                cmdList->CopyTextureRegion(&dstLoc, 0, 0, 0, &srcLoc, nullptr);

                auto bDecRestore = makeTransition(decodedTex.Get(), D3D12_RESOURCE_STATE_COPY_SOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
                cmdList->ResourceBarrier(1, &bDecRestore);
            } else {
                D3D12_RESOURCE_BARRIER bUav[3] = {
                    makeUavBarrier(outputInterpTex.Get()),
                    makeUavBarrier(outputRealTex.Get()),
                    makeUavBarrier(disableInterpBuf.Get())
                };
                cmdList->ResourceBarrier(3, bUav);
            }
        }

        // 4. Restore all shared textures back to UNORDERED_ACCESS
        D3D12_RESOURCE_BARRIER bRestore[5] = {
            makeTransition(backbufferTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS),
            makeTransition(colorSrcTex, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS),
            makeTransition(compDepthTex, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS),
            makeTransition(ndcDepthTex, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS),
            makeTransition(motionVecTex, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS)
        };
        cmdList->ResourceBarrier(5, bRestore);

        cmdList->Close();
        ID3D12CommandList* lists[] = { cmdList };
        queue->ExecuteCommandLists(1, lists);
        waitFn();

        if (params.hasViewProjMatrices) {
            std::memcpy(prevVpD3d, curVpD3d, sizeof(prevVpD3d));
            hasPrevVpD3d = true;
            prevDepthInverted = depthInverted;
        }
        const double fgEvalMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tFgStart).count();
        const uint32_t disFlag = disableInterpRbPtr ? static_cast<uint32_t>(disableInterpRbPtr[0]) : 0u;
        {
            char dbuf[192] = {};
            std::snprintf(
                dbuf, sizeof(dbuf),
                "reset=%d(f=%d,p=%d,vp=%d,mat=%d) evalOk=%d er=0x%X dis=%u fgMs=%.1f",
                doReset ? 1 : 0, forceReset ? 1 : 0, resetPending ? 1 : 0, hasPrevVpD3d ? 1 : 0, matricesOk ? 1 : 0,
                evalOk ? 1 : 0, static_cast<unsigned>(lastEr), disFlag, fgEvalMs
            );
            lastDiag = dbuf;
        }
        resetPending = false;

        if (doReset || !evalOk) {
            return evalOk;
        }

        // Honor DLSS-G automatic scene-cut detection hint
        if (disableInterpRbPtr && disableInterpRbPtr[0] != 0u) {
            lastGeneratedCount = 0;
            return true;
        }

        const size_t tightRow = static_cast<size_t>(dw) * 8u;
        const size_t elemCount = static_cast<size_t>(dw) * dh * 4u;
        for (uint32_t i = 0; i < numGenWanted; ++i) {
            hostGenFrames[i].resize(elemCount);
            const uint8_t* src = genReadbackPtr[i];
            if (!src) {
                lastGeneratedCount = 0;
                return false;
            }
            uint8_t* dst = reinterpret_cast<uint8_t*>(hostGenFrames[i].data());
            if (static_cast<size_t>(genRowPitch) == tightRow) {
                std::memcpy(dst, src, tightRow * dh);
            } else {
                for (uint32_t y = 0; y < dh; ++y) {
                    std::memcpy(dst + y * tightRow, src + static_cast<size_t>(y) * genRowPitch, tightRow);
                }
            }
        }
        lastGeneratedCount = numGenWanted;
        lastGeneratedW = dw;
        lastGeneratedH = dh;
        return true;
    }

#endif
    bool prepareExternalFrame(
        ID3D12Device* dev,
        HMODULE hD3d12,
        ID3D12CommandAllocator* alloc,
        ID3D12GraphicsCommandList* cmdList,
        ID3D12CommandQueue* queue,
        const std::function<void()>& waitFn,
        const uint16_t* rgba16f,
        const float* glDepth32f,
        uint32_t w, uint32_t h,
        const RtxFrameParams& params,
        bool forceReset,
        ID3D12Resource* sceneMotion = nullptr, ID3D12Resource* sceneDepth = nullptr,
        uint32_t motionW = 0, uint32_t motionH = 0
    ) {
        if (!dev || !rgba16f || !glDepth32f || w < 64u || h < 64u) return false;
        if (!ensurePipelines(dev, hD3d12)) return false;
        if (!ensureExternalResources(dev, w, h)) return false;

        // 1. Copy RGBA16F color & R32F GL depth into mapped GPU upload buffers
        const size_t colTight = static_cast<size_t>(w) * 8u;
        const uint8_t* colSrc = reinterpret_cast<const uint8_t*>(rgba16f);
        if (static_cast<size_t>(extColorRowPitch) == colTight) {
            std::memcpy(extColorUploadPtr, colSrc, colTight * h);
        } else {
            for (uint32_t y = 0; y < h; ++y) {
                std::memcpy(extColorUploadPtr + static_cast<size_t>(y) * extColorRowPitch, colSrc + y * colTight, colTight);
            }
        }
        const size_t depTight = static_cast<size_t>(w) * 4u;
        const uint8_t* depSrc = reinterpret_cast<const uint8_t*>(glDepth32f);
        if (static_cast<size_t>(extDepthRowPitch) == depTight) {
            std::memcpy(extDepthUploadPtr, depSrc, depTight * h);
        } else {
            for (uint32_t y = 0; y < h; ++y) {
                std::memcpy(extDepthUploadPtr + static_cast<size_t>(y) * extDepthRowPitch, depSrc + y * depTight, depTight);
            }
        }

        // 2. Populate camera motion-vector CB
        struct ExtMvecCbData {
            float invCurVP[16];
            float prevVP[16];
            uint32_t w, h, hasPrev, hasRtxMvec;
            uint32_t rtxW, rtxH, pad0, pad1;
        };
        ExtMvecCbData mcb = {};
        std::memcpy(mcb.invCurVP, params.invViewProj, sizeof(mcb.invCurVP));
        if (hasPrevExtVp && !forceReset && !resetPending) {
            std::memcpy(mcb.prevVP, prevExtVp, sizeof(mcb.prevVP));
            mcb.hasPrev = 1u;
        } else {
            std::memcpy(mcb.prevVP, params.viewProj, sizeof(mcb.prevVP));
            mcb.hasPrev = 0u;
        }
        mcb.w = w;
        mcb.h = h;
        mcb.hasRtxMvec = (sceneMotion && sceneDepth && mcb.hasPrev) ? 1u : 0u;
        mcb.rtxW = motionW;
        mcb.rtxH = motionH;
        std::memcpy(extMvecCbPtr, &mcb, sizeof(mcb));

        // 3. Upload color/depth to GPU textures and compute exact camera motion vectors in one compute dispatch
        if (FAILED(alloc->Reset()) || FAILED(cmdList->Reset(alloc, nullptr))) return false;
        D3D12_SHADER_RESOURCE_VIEW_DESC motionSrv = {};
        motionSrv.Format = DXGI_FORMAT_R16G16_FLOAT;
        motionSrv.ViewDimension = D3D12_SRV_DIMENSION_TEXTURE2D;
        motionSrv.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        motionSrv.Texture2D.MipLevels = 1;
        dev->CreateShaderResourceView(mcb.hasRtxMvec ? sceneMotion : nullptr, &motionSrv, fgCpu(9));
        motionSrv.Format = DXGI_FORMAT_R32_FLOAT;
        dev->CreateShaderResourceView(mcb.hasRtxMvec ? sceneDepth : nullptr, &motionSrv, fgCpu(10));
        if (mcb.hasRtxMvec) {
            D3D12_RESOURCE_BARRIER toRead[] = {
                makeTransition(sceneMotion, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
                makeTransition(sceneDepth, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE)
            };
            cmdList->ResourceBarrier(2, toRead);
        }
        D3D12_RESOURCE_BARRIER bToCopy[2] = {
            makeTransition(extColorTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_DEST),
            makeTransition(extDepthTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_DEST)
        };
        cmdList->ResourceBarrier(2, bToCopy);

        D3D12_TEXTURE_COPY_LOCATION srcCol = {}, dstCol = {};
        srcCol.pResource = extColorUpload.Get();
        srcCol.Type = D3D12_TEXTURE_COPY_TYPE_PLACED_FOOTPRINT;
        srcCol.PlacedFootprint.Footprint.Format = DXGI_FORMAT_R16G16B16A16_FLOAT;
        srcCol.PlacedFootprint.Footprint.Width = w;
        srcCol.PlacedFootprint.Footprint.Height = h;
        srcCol.PlacedFootprint.Footprint.Depth = 1;
        srcCol.PlacedFootprint.Footprint.RowPitch = extColorRowPitch;
        dstCol.pResource = extColorTex.Get();
        dstCol.Type = D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX;
        cmdList->CopyTextureRegion(&dstCol, 0, 0, 0, &srcCol, nullptr);

        D3D12_TEXTURE_COPY_LOCATION srcDep = {}, dstDep = {};
        srcDep.pResource = extDepthUpload.Get();
        srcDep.Type = D3D12_TEXTURE_COPY_TYPE_PLACED_FOOTPRINT;
        srcDep.PlacedFootprint.Footprint.Format = DXGI_FORMAT_R32_FLOAT;
        srcDep.PlacedFootprint.Footprint.Width = w;
        srcDep.PlacedFootprint.Footprint.Height = h;
        srcDep.PlacedFootprint.Footprint.Depth = 1;
        srcDep.PlacedFootprint.Footprint.RowPitch = extDepthRowPitch;
        dstDep.pResource = extDepthTex.Get();
        dstDep.Type = D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX;
        cmdList->CopyTextureRegion(&dstDep, 0, 0, 0, &srcDep, nullptr);

        D3D12_RESOURCE_BARRIER bAfterCopy[2] = {
            makeTransition(extColorTex.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_UNORDERED_ACCESS),
            makeTransition(extDepthTex.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE)
        };
        cmdList->ResourceBarrier(2, bAfterCopy);

        ID3D12DescriptorHeap* heaps[] = { fgDescHeap.Get() };
        cmdList->SetDescriptorHeaps(1, heaps);
        cmdList->SetComputeRootSignature(extMvecRootSig.Get());
        cmdList->SetPipelineState(extMvecPso.Get());
        cmdList->SetComputeRootConstantBufferView(0, extMvecCb->GetGPUVirtualAddress());
        cmdList->SetComputeRootDescriptorTable(1, fgGpu(8));
        cmdList->SetComputeRootDescriptorTable(2, fgGpu(11));
        cmdList->Dispatch((w + 7u) / 8u, (h + 7u) / 8u, 1u);

        D3D12_RESOURCE_BARRIER bAfterMv[2] = {
            makeTransition(extDepthTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS),
            makeUavBarrier(extMvecTex.Get())
        };
        cmdList->ResourceBarrier(2, bAfterMv);
        if (mcb.hasRtxMvec) {
            D3D12_RESOURCE_BARRIER toWrite[] = {
                makeTransition(sceneMotion, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS),
                makeTransition(sceneDepth, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS)
            };
            cmdList->ResourceBarrier(2, toWrite);
        }
        if (FAILED(cmdList->Close())) return false;
        ID3D12CommandList* prepLists[] = { cmdList };
        queue->ExecuteCommandLists(1, prepLists);
        waitFn();

        std::memcpy(prevExtVp, params.viewProj, sizeof(prevExtVp));
        hasPrevExtVp = true;
        return true;
    }

#ifdef REATOON_HAS_DLSS
    bool evaluateExternal(
        ID3D12Device* dev, HMODULE hD3d12, ID3D12CommandAllocator* alloc,
        ID3D12GraphicsCommandList* cmdList, ID3D12CommandQueue* queue,
        const std::function<void()>& waitFn, const uint16_t* rgba16f,
        const float* glDepth32f, uint32_t w, uint32_t h,
        const RtxFrameParams& params, bool forceReset
    ) {
        lastGeneratedCount = 0;
        if (!available || !ensureFeature(dev, hD3d12, alloc, cmdList, queue, waitFn, w, h, w, h)) return false;
        if (!prepareExternalFrame(dev, hD3d12, alloc, cmdList, queue, waitFn,
                                  rgba16f, glDepth32f, w, h, params, forceReset)) return false;
        // 4. Evaluate NVIDIA DLSS-G on the full composited viewport (RTX + aiToon + non-toon + background!)
        RtxFrameParams extParams = params;
        extParams.fgFillBgOnMiss = false; // Background is already present in full-viewport rgba16f
        return evaluateMultiFrame(
            dev, alloc, cmdList, queue, waitFn,
            extColorTex.Get(), w, h,
            extDepthTex.Get(), extDepthTex.Get(), extMvecTex.Get(),
            w, h, w, h,
            extParams,
            0.0f, 0.0f,
            extParams.dlssFgMultiplier,
            forceReset,
            false
        );
    }

    // Fully GPU-only Zero-Copy DLSS-G evaluation (zero glReadPixels, zero CPU memcpy, zero waitGpu stalls!):
    // - When computeExtMvec == true: reads GL-written shared color/depth in COMMON state, computes camera mvecs,
    //   runs 1..K NGX DLSS-G + decode + CopyResource into sharedGenOutTex[0..K-1] in ONE single command list!
    // - When computeExtMvec == false: reads DX12 RTX textures in UNORDERED_ACCESS state and outputs directly
    //   into sharedGenOutTex[0..K-1] in ONE single command list!
    bool evaluateMultiFrameZeroCopy(
        ID3D12Device* dev,
        ID3D12CommandAllocator* alloc,
        ID3D12GraphicsCommandList* cmdList,
        ID3D12CommandQueue* queue,
        ID3D12Fence* waitFence,
        uint64_t waitInteropVal,
        ID3D12Fence* signalFence,
        uint64_t signalInteropVal,
        ID3D12Resource* colorSrcTex,
        D3D12_RESOURCE_STATES colorSrcState,
        uint32_t srcW, uint32_t srcH,
        ID3D12Resource* compDepthTex,
        D3D12_RESOURCE_STATES compDepthState,
        ID3D12Resource* ndcDepthTex,
        D3D12_RESOURCE_STATES ndcDepthState,
        ID3D12Resource* motionVecTex,
        D3D12_RESOURCE_STATES motionVecState,
        ID3D12Resource* const* sharedGenOutTex,
        uint32_t maxGenOutSlots,
        uint32_t rw, uint32_t rh,
        uint32_t dw, uint32_t dh,
        const RtxFrameParams& params,
        float jitterX, float jitterY,
        uint32_t requestedMult,
        bool forceReset,
        bool computeExtMvec,
        uint32_t& outGenCount,
        ID3D12Resource* extRtxMvecTex = nullptr,
        ID3D12Resource* extRtxCompDepthTex = nullptr,
        uint32_t extRtxW = 0u,
        uint32_t extRtxH = 0u
    ) {
        outGenCount = 0u;
        lastGeneratedCount = 0u;
        if (!available || !fgHandle || !fgParams || !colorSrcTex || !compDepthTex || !ndcDepthTex || !sharedGenOutTex) {
            return false;
        }
        const uint32_t clampedMult = static_cast<uint32_t>(std::clamp<int>(
            static_cast<int>(requestedMult), 2, std::max(maxMultiplier, 2)));
        const uint32_t numGenWanted = std::min(clampedMult - 1u, std::min(kMaxGeneratedFrames, maxGenOutSlots));
        if (numGenWanted == 0u) return false;
        for (uint32_t i = 0; i < numGenWanted; ++i) {
            if (!sharedGenOutTex[i]) return false;
        }
        ID3D12Resource* activeMvec = computeExtMvec ? extMvecTex.Get() : motionVecTex;
        if (!activeMvec) return false;
        if (computeExtMvec && !extMvecCbPtr) return false;

        // Bind per-frame SRVs into slots 0, 1 (and slot 8 for external camera mvec depth)
        D3D12_SHADER_RESOURCE_VIEW_DESC srvColor = {};
        srvColor.Format = DXGI_FORMAT_R16G16B16A16_FLOAT;
        srvColor.ViewDimension = D3D12_SRV_DIMENSION_TEXTURE2D;
        srvColor.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        srvColor.Texture2D.MipLevels = 1;
        dev->CreateShaderResourceView(colorSrcTex, &srvColor, fgCpu(0));

        D3D12_SHADER_RESOURCE_VIEW_DESC srvDepth = {};
        srvDepth.Format = DXGI_FORMAT_R32_FLOAT;
        srvDepth.ViewDimension = D3D12_SRV_DIMENSION_TEXTURE2D;
        srvDepth.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        srvDepth.Texture2D.MipLevels = 1;
        dev->CreateShaderResourceView(compDepthTex, &srvDepth, fgCpu(1));
        const bool useRtxMvecOverlay = computeExtMvec && extRtxMvecTex && extRtxCompDepthTex && extRtxW > 0u && extRtxH > 0u &&
                                       hasPrevExtVp && !forceReset && !resetPending;
        if (computeExtMvec) {
            dev->CreateShaderResourceView(compDepthTex, &srvDepth, fgCpu(8));
            D3D12_SHADER_RESOURCE_VIEW_DESC srvRtxMv = {};
            srvRtxMv.Format = DXGI_FORMAT_R16G16_FLOAT;
            srvRtxMv.ViewDimension = D3D12_SRV_DIMENSION_TEXTURE2D;
            srvRtxMv.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
            srvRtxMv.Texture2D.MipLevels = 1;
            dev->CreateShaderResourceView(useRtxMvecOverlay ? extRtxMvecTex : nullptr, &srvRtxMv, fgCpu(9));
            dev->CreateShaderResourceView(useRtxMvecOverlay ? extRtxCompDepthTex : nullptr, &srvDepth, fgCpu(10));
            struct ExtMvecCbData {
                float invCurVP[16];
                float prevVP[16];
                uint32_t w, h, hasPrev, hasRtxMvec;
                uint32_t rtxW, rtxH, pad0, pad1;
            };
            ExtMvecCbData mcb = {};
            std::memcpy(mcb.invCurVP, params.invViewProj, sizeof(mcb.invCurVP));
            if (hasPrevExtVp && !forceReset && !resetPending) {
                std::memcpy(mcb.prevVP, prevExtVp, sizeof(mcb.prevVP));
                mcb.hasPrev = 1u;
            } else {
                std::memcpy(mcb.prevVP, params.viewProj, sizeof(mcb.prevVP));
                mcb.hasPrev = 0u;
            }
            mcb.w = rw;
            mcb.h = rh;
            mcb.hasRtxMvec = useRtxMvecOverlay ? 1u : 0u;
            mcb.rtxW = extRtxW;
            mcb.rtxH = extRtxH;
            std::memcpy(extMvecCbPtr, &mcb, sizeof(mcb));
        }

        const bool depthInverted = !computeExtMvec;
        // Build row-major D3D12 clip-space matrices in double precision
        float viewToClip[16] = {};
        float clipToView[16] = {};
        float clipToLens[16] = {
            1, 0, 0, 0,
            0, 1, 0, 0,
            0, 0, 1, 0,
            0, 0, 0, 1
        };
        double curVpD3d[16] = {};
        double invCurVpD3d[16] = {};
        float clipToPrevClip[16] = {
            1, 0, 0, 0,
            0, 1, 0, 0,
            0, 0, 1, 0,
            0, 0, 0, 1
        };
        float prevClipToClip[16] = {
            1, 0, 0, 0,
            0, 1, 0, 0,
            0, 0, 1, 0,
            0, 0, 0, 1
        };

        bool matricesOk = false;
        if (params.hasViewProjMatrices) {
            double viewD[16], projD[16], invProjD[16];
            for (int i = 0; i < 16; ++i) {
                viewD[i] = static_cast<double>(params.viewMatrix[i]);
                projD[i] = static_cast<double>(params.projMatrix[i]);
                viewToClip[i] = params.projMatrix[i];
            }
            mul4x4d(viewD, projD, curVpD3d);
            bool invProjOk = invert4x4d(projD, invProjD);
            bool invVpOk = invert4x4d(curVpD3d, invCurVpD3d);
            if (invProjOk && invVpOk) {
                for (int i = 0; i < 16; ++i) clipToView[i] = static_cast<float>(invProjD[i]);
                matricesOk = true;
                if (hasPrevVpD3d && prevDepthInverted == depthInverted) {
                    double c2pD[16], p2cD[16];
                    mul4x4d(invCurVpD3d, prevVpD3d, c2pD);
                    if (invert4x4d(c2pD, p2cD)) {
                        for (int i = 0; i < 16; ++i) {
                            clipToPrevClip[i] = static_cast<float>(c2pD[i]);
                            prevClipToClip[i] = static_cast<float>(p2cD[i]);
                        }
                    } else {
                        matricesOk = false;
                    }
                }
            }
        }
        const bool doReset = forceReset || resetPending || !hasPrevVpD3d || (prevDepthInverted != depthInverted) || !matricesOk;
        ++backbufferFrameId;

        FgConvConstants convCb = {};
        convCb.dstW = dw;
        convCb.dstH = dh;
        convCb.srcW = srcW;
        convCb.srcH = srcH;
        convCb.depthW = rw;
        convCb.depthH = rh;
        convCb.modeFlags = (usePqHdr ? 1u : 0u)
                         | ((!computeExtMvec && params.fgFillBgOnMiss) ? 2u : 0u)
                         | (params.fgBgGradient ? 4u : 0u);
        convCb.bgTop[0] = params.fgBgTop[0]; convCb.bgTop[1] = params.fgBgTop[1]; convCb.bgTop[2] = params.fgBgTop[2]; convCb.bgTop[3] = 1.0f;
        convCb.bgBot[0] = params.fgBgBot[0]; convCb.bgBot[1] = params.fgBgBot[1]; convCb.bgBot[2] = params.fgBgBot[2]; convCb.bgBot[3] = 1.0f;

        auto tFgStart = std::chrono::steady_clock::now();
        alloc->Reset();
        cmdList->Reset(alloc, nullptr);

        // Transition inputs to NON_PIXEL_SHADER_RESOURCE (deduplicating compDepthTex == ndcDepthTex)
        std::vector<D3D12_RESOURCE_BARRIER> bIn;
        bIn.reserve(4);
        if (colorSrcState != D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE) {
            bIn.push_back(makeTransition(colorSrcTex, colorSrcState, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE));
        }
        if (compDepthState != D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE) {
            bIn.push_back(makeTransition(compDepthTex, compDepthState, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE));
        }
        if (ndcDepthTex != compDepthTex && ndcDepthState != D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE) {
            bIn.push_back(makeTransition(ndcDepthTex, ndcDepthState, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE));
        }
        if (!computeExtMvec && motionVecState != D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE) {
            bIn.push_back(makeTransition(activeMvec, motionVecState, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE));
        }
        if (useRtxMvecOverlay) {
            bIn.push_back(makeTransition(extRtxMvecTex, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE));
            bIn.push_back(makeTransition(extRtxCompDepthTex, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE));
        }
        if (!bIn.empty()) {
            cmdList->ResourceBarrier(static_cast<UINT>(bIn.size()), bIn.data());
        }

        ID3D12DescriptorHeap* heaps[] = { fgDescHeap.Get() };
        cmdList->SetDescriptorHeaps(1, heaps);

        // Optional external camera + RTX per-object motion-vector pass fused into THIS single command list!
        if (computeExtMvec) {
            cmdList->SetComputeRootSignature(extMvecRootSig.Get());
            cmdList->SetPipelineState(extMvecPso.Get());
            cmdList->SetComputeRootConstantBufferView(0, extMvecCb->GetGPUVirtualAddress());
            cmdList->SetComputeRootDescriptorTable(1, fgGpu(8));
            cmdList->SetComputeRootDescriptorTable(2, fgGpu(11));
            cmdList->Dispatch((rw + 7u) / 8u, (rh + 7u) / 8u, 1u);
            std::vector<D3D12_RESOURCE_BARRIER> bMvDone;
            bMvDone.push_back(makeTransition(activeMvec, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE));
            if (useRtxMvecOverlay) {
                bMvDone.push_back(makeTransition(extRtxMvecTex, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                bMvDone.push_back(makeTransition(extRtxCompDepthTex, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            }
            cmdList->ResourceBarrier(static_cast<UINT>(bMvDone.size()), bMvDone.data());
        }

        // 1. Encode RGBA16F linear -> R10G10B10A2 ST.2084 PQ (or RGBA8 SDR) backbuffer
        cmdList->SetComputeRootSignature(convRootSig.Get());
        cmdList->SetPipelineState(encodePso.Get());
        cmdList->SetComputeRoot32BitConstants(0, 16, &convCb, 0);
        cmdList->SetComputeRootDescriptorTable(1, fgGpu(0));
        cmdList->SetComputeRootDescriptorTable(2, fgGpu(6));
        const uint32_t gx = (dw + 7u) / 8u;
        const uint32_t gy = (dh + 7u) / 8u;
        cmdList->Dispatch(gx, gy, 1);

        auto bBbToSrv = makeTransition(backbufferTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        cmdList->ResourceBarrier(1, &bBbToSrv);

        // 2. Populate NGX DLSS-G parameters
        fgParams->Set("DLSSG.Backbuffer", backbufferTex.Get());
        fgParams->Set("DLSSG.Depth", ndcDepthTex);
        fgParams->Set("DLSSG.MVecs", activeMvec);
        fgParams->Set("DLSSG.HUDLess", static_cast<ID3D12Resource*>(nullptr));
        fgParams->Set("DLSSG.UI", static_cast<ID3D12Resource*>(nullptr));
        fgParams->Set("DLSSG.UIAlpha", static_cast<ID3D12Resource*>(nullptr));
        fgParams->Set("DLSSG.BidirectionalDistortionField", static_cast<ID3D12Resource*>(nullptr));
        fgParams->Set("DLSSG.OutputInterpolated", outputInterpTex.Get());
        fgParams->Set("DLSSG.OutputReal", outputRealTex.Get());
        fgParams->Set("DLSSG.OutputDisableInterpolation", disableInterpBuf.Get());
        fgParams->Set("DLSSG.BackbufferFrameID", static_cast<unsigned long long>(backbufferFrameId));

        fgParams->Set("DLSSG.CameraViewToClip", static_cast<void*>(viewToClip));
        fgParams->Set("DLSSG.ClipToCameraView", static_cast<void*>(clipToView));
        fgParams->Set("DLSSG.ClipToLensClip", static_cast<void*>(clipToLens));
        fgParams->Set("DLSSG.ClipToPrevClip", static_cast<void*>(clipToPrevClip));
        fgParams->Set("DLSSG.PrevClipToClip", static_cast<void*>(prevClipToClip));

        fgParams->Set("DLSSG.JitterOffsetX", jitterX);
        fgParams->Set("DLSSG.JitterOffsetY", jitterY);
        fgParams->Set("DLSSG.MvecScaleX", 1.0f / static_cast<float>(std::max(rw, 1u)));
        fgParams->Set("DLSSG.MvecScaleY", 1.0f / static_cast<float>(std::max(rh, 1u)));
        fgParams->Set("DLSSG.CameraPinholeOffsetX", 0.0f);
        fgParams->Set("DLSSG.CameraPinholeOffsetY", 0.0f);

        fgParams->Set("DLSSG.CameraPosX", params.camPos[0]);
        fgParams->Set("DLSSG.CameraPosY", params.camPos[1]);
        fgParams->Set("DLSSG.CameraPosZ", params.camPos[2]);
        fgParams->Set("DLSSG.CameraUpX", -params.camUp[0]);
        fgParams->Set("DLSSG.CameraUpY", -params.camUp[1]);
        fgParams->Set("DLSSG.CameraUpZ", -params.camUp[2]);
        fgParams->Set("DLSSG.CameraRightX", params.camRight[0]);
        fgParams->Set("DLSSG.CameraRightY", params.camRight[1]);
        fgParams->Set("DLSSG.CameraRightZ", params.camRight[2]);
        fgParams->Set("DLSSG.CameraFwdX", params.camFwd[0]);
        fgParams->Set("DLSSG.CameraFwdY", params.camFwd[1]);
        fgParams->Set("DLSSG.CameraFwdZ", params.camFwd[2]);

        fgParams->Set("DLSSG.CameraNear", std::max(params.camNear, 1e-4f));
        fgParams->Set("DLSSG.CameraFar", std::max(params.camFar, params.camNear + 1.0f));
        fgParams->Set("DLSSG.CameraFOV", std::clamp(params.camFovY, 0.05f, 3.0f));
        fgParams->Set("DLSSG.CameraAspectRatio", static_cast<float>(dw) / static_cast<float>(std::max(dh, 1u)));

        fgParams->Set("DLSSG.ColorBuffersHDR", static_cast<unsigned int>(usePqHdr ? 1u : 0u));
        fgParams->Set("DLSSG.DepthInverted", static_cast<unsigned int>(depthInverted ? 1u : 0u));
        fgParams->Set("DLSSG.CameraMotionIncluded", static_cast<unsigned int>(1u));
        fgParams->Set("DLSSG.AutomodeOverrideReset", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.NotRenderingGameFrames", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.OrthoProjection", static_cast<unsigned int>(params.camIsOrtho ? 1u : 0u));
        fgParams->Set("DLSSG.MvecInvalidValue", 0.0f);
        fgParams->Set("DLSSG.MvecDilated", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.MvecJittered", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.MenuDetectionEnabled", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.MinRelativeLinearDepthObjectSeparation", 40.0f);

        fgParams->Set("DLSSG.BackbufferSubrectBaseX", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.BackbufferSubrectBaseY", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.BackbufferSubrectWidth", static_cast<unsigned int>(dw));
        fgParams->Set("DLSSG.BackbufferSubrectHeight", static_cast<unsigned int>(dh));
        fgParams->Set("DLSSG.MVecsSubrectBaseX", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.MVecsSubrectBaseY", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.MVecsSubrectWidth", static_cast<unsigned int>(rw));
        fgParams->Set("DLSSG.MVecsSubrectHeight", static_cast<unsigned int>(rh));
        fgParams->Set("DLSSG.DepthSubrectBaseX", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.DepthSubrectBaseY", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.DepthSubrectWidth", static_cast<unsigned int>(rw));
        fgParams->Set("DLSSG.DepthSubrectHeight", static_cast<unsigned int>(rh));
        fgParams->Set("DLSSG.HUDLessSubrectBaseX", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.HUDLessSubrectBaseY", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.HUDLessSubrectWidth", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.HUDLessSubrectHeight", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.UISubrectBaseX", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.UISubrectBaseY", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.UISubrectWidth", static_cast<unsigned int>(0u));
        fgParams->Set("DLSSG.UISubrectHeight", static_cast<unsigned int>(0u));

        // 3. Evaluate DLSS-G for each intermediate frame idx = 1 .. K directly into shared GPU textures!
        const uint32_t evalLoops = doReset ? 1u : numGenWanted;
        bool evalOk = true;
        NVSDK_NGX_Result lastEr = NVSDK_NGX_Result_Success;
        for (uint32_t idx = 1u; idx <= evalLoops; ++idx) {
            fgParams->Set("DLSSG.MultiFrameCount", static_cast<unsigned int>(doReset ? 1u : numGenWanted));
            fgParams->Set("DLSSG.MultiFrameIndex", static_cast<unsigned int>(idx));
            fgParams->Set("DLSSG.Reset", static_cast<unsigned int>(doReset ? 1u : 0u));

            NVSDK_NGX_Result er = NVSDK_NGX_D3D12_EvaluateFeature(cmdList, fgHandle, fgParams, nullptr);
            lastEr = er;
            if (NVSDK_NGX_FAILED(er)) {
                evalOk = false;
                break;
            }

            if (!doReset) {
                D3D12_RESOURCE_BARRIER bToDec[2] = {
                    makeTransition(outputInterpTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
                    makeTransition(disableInterpBuf.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE)
                };
                cmdList->ResourceBarrier(2, bToDec);

                cmdList->SetDescriptorHeaps(1, heaps);
                cmdList->SetComputeRootSignature(convRootSig.Get());
                cmdList->SetPipelineState(decodePso.Get());
                cmdList->SetComputeRoot32BitConstants(0, 16, &convCb, 0);
                cmdList->SetComputeRootDescriptorTable(1, fgGpu(3));
                cmdList->SetComputeRootDescriptorTable(2, fgGpu(7));
                cmdList->Dispatch(gx, gy, 1);

                ID3D12Resource* dstShared = sharedGenOutTex[idx - 1u];
                D3D12_RESOURCE_BARRIER bToCopy[4] = {
                    makeTransition(decodedTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE),
                    makeTransition(outputInterpTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS),
                    makeTransition(disableInterpBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS),
                    makeTransition(dstShared, D3D12_RESOURCE_STATE_COMMON, D3D12_RESOURCE_STATE_COPY_DEST)
                };
                cmdList->ResourceBarrier(4, bToCopy);

                cmdList->CopyResource(dstShared, decodedTex.Get());

                D3D12_RESOURCE_BARRIER bAfterCopy[2] = {
                    makeTransition(decodedTex.Get(), D3D12_RESOURCE_STATE_COPY_SOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS),
                    makeTransition(dstShared, D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_COMMON)
                };
                cmdList->ResourceBarrier(2, bAfterCopy);
            } else {
                D3D12_RESOURCE_BARRIER bUav[3] = {
                    makeUavBarrier(outputInterpTex.Get()),
                    makeUavBarrier(outputRealTex.Get()),
                    makeUavBarrier(disableInterpBuf.Get())
                };
                cmdList->ResourceBarrier(3, bUav);
            }
        }

        // 4. Restore all textures back to their entry states
        std::vector<D3D12_RESOURCE_BARRIER> bRestore;
        bRestore.reserve(5);
        bRestore.push_back(makeTransition(backbufferTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
        if (colorSrcState != D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE) {
            bRestore.push_back(makeTransition(colorSrcTex, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, colorSrcState));
        }
        if (compDepthState != D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE) {
            bRestore.push_back(makeTransition(compDepthTex, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, compDepthState));
        }
        if (ndcDepthTex != compDepthTex && ndcDepthState != D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE) {
            bRestore.push_back(makeTransition(ndcDepthTex, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, ndcDepthState));
        }
        const D3D12_RESOURCE_STATES mvRestoreState = computeExtMvec ? D3D12_RESOURCE_STATE_UNORDERED_ACCESS : motionVecState;
        if (mvRestoreState != D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE) {
            bRestore.push_back(makeTransition(activeMvec, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, mvRestoreState));
        }
        cmdList->ResourceBarrier(static_cast<UINT>(bRestore.size()), bRestore.data());

        cmdList->Close();
        ID3D12CommandList* lists[] = { cmdList };
        if (waitInteropVal > 0 && waitFence) {
            queue->Wait(waitFence, waitInteropVal);
        }
        queue->ExecuteCommandLists(1, lists);
        if (signalInteropVal > 0 && signalFence) {
            queue->Signal(signalFence, signalInteropVal);
        }

        if (computeExtMvec) {
            std::memcpy(prevExtVp, params.viewProj, sizeof(prevExtVp));
            hasPrevExtVp = true;
        }
        if (params.hasViewProjMatrices) {
            std::memcpy(prevVpD3d, curVpD3d, sizeof(prevVpD3d));
            hasPrevVpD3d = true;
            prevDepthInverted = depthInverted;
        }
        const double fgSubMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tFgStart).count();
        {
            char dbuf[192] = {};
            std::snprintf(
                dbuf, sizeof(dbuf),
                "zc=1 reset=%d(f=%d,p=%d,vp=%d,mat=%d) evalOk=%d er=0x%X subMs=%.1f",
                doReset ? 1 : 0, forceReset ? 1 : 0, resetPending ? 1 : 0, hasPrevVpD3d ? 1 : 0, matricesOk ? 1 : 0,
                evalOk ? 1 : 0, static_cast<unsigned>(lastEr), fgSubMs
            );
            lastDiag = dbuf;
        }
        resetPending = false;

        if (!doReset && evalOk) {
            outGenCount = numGenWanted;
            lastGeneratedCount = numGenWanted;
            lastGeneratedW = dw;
            lastGeneratedH = dh;
        }
        return evalOk;
    }

    void shutdown() {
        if (isProcessShuttingDown()) {
            fgHandle = nullptr;
            fgParams = nullptr;
            disableInterpRbPtr = nullptr;
            extColorUploadPtr = nullptr;
            extDepthUploadPtr = nullptr;
            extMvecCbPtr = nullptr;
            for (uint32_t i = 0; i < kMaxGeneratedFrames; ++i) genReadbackPtr[i] = nullptr;
            available = false;
            maxMultiplier = 1;
            lastGeneratedCount = 0;
            return;
        }
        releaseFeature();
        encodePso.Reset();
        decodePso.Reset();
        convRootSig.Reset();
        extMvecPso.Reset();
        extMvecRootSig.Reset();
        fgDescHeap.Reset();
        if (fgParams) {
            NVSDK_NGX_D3D12_DestroyParameters(fgParams);
            fgParams = nullptr;
        }
        if (hD3dCompiler) {
            FreeLibrary(hD3dCompiler);
            hD3dCompiler = nullptr;
        }
        available = false;
        maxMultiplier = 1;
        lastGeneratedCount = 0;
    }
#else
    bool init(ID3D12Device*, bool, const RtxGpuInfo&, const std::string&) {
        available = false;
        maxMultiplier = 1;
        status = "DLSS Frame Generation disabled (built without NGX SDK)";
        return false;
    }
    bool ensureFeature(ID3D12Device*, HMODULE, ID3D12CommandAllocator*, ID3D12GraphicsCommandList*, ID3D12CommandQueue*, const std::function<void()>&, uint32_t, uint32_t, uint32_t, uint32_t) {
        return false;
    }
    bool evaluateMultiFrame(ID3D12Device*, ID3D12CommandAllocator*, ID3D12GraphicsCommandList*, ID3D12CommandQueue*, const std::function<void()>&, ID3D12Resource*, uint32_t, uint32_t, ID3D12Resource*, ID3D12Resource*, ID3D12Resource*, uint32_t, uint32_t, uint32_t, uint32_t, const RtxFrameParams&, float, float, uint32_t, bool, bool = true) {
        lastGeneratedCount = 0;
        return false;
    }
    bool evaluateExternal(ID3D12Device*, HMODULE, ID3D12CommandAllocator*, ID3D12GraphicsCommandList*, ID3D12CommandQueue*, const std::function<void()>&, const uint16_t*, const float*, uint32_t, uint32_t, const RtxFrameParams&, bool) {
        lastGeneratedCount = 0;
        return false;
    }
    bool evaluateMultiFrameZeroCopy(ID3D12Device*, ID3D12CommandAllocator*, ID3D12GraphicsCommandList*, ID3D12CommandQueue*, ID3D12Fence*, uint64_t, ID3D12Fence*, uint64_t, ID3D12Resource*, D3D12_RESOURCE_STATES, uint32_t, uint32_t, ID3D12Resource*, D3D12_RESOURCE_STATES, ID3D12Resource*, D3D12_RESOURCE_STATES, ID3D12Resource*, D3D12_RESOURCE_STATES, ID3D12Resource* const*, uint32_t, uint32_t, uint32_t, uint32_t, uint32_t, const RtxFrameParams&, float, float, uint32_t, bool, bool, uint32_t& outGenCount, ID3D12Resource* = nullptr, ID3D12Resource* = nullptr, uint32_t = 0u, uint32_t = 0u) {
        outGenCount = 0u;
        lastGeneratedCount = 0u;
        return false;
    }
    void releaseFeature() {}
    void shutdown() {
        if (!isProcessShuttingDown()) {
            releaseExternalResources();
            encodePso.Reset(); decodePso.Reset(); convRootSig.Reset();
            extMvecPso.Reset(); extMvecRootSig.Reset(); fgDescHeap.Reset();
            if (hD3dCompiler) { FreeLibrary(hD3dCompiler); hD3dCompiler = nullptr; }
        }
        available = false;
        maxMultiplier = 1;
        lastGeneratedCount = 0;
    }
#endif
};

} // namespace

struct RtxEngine::Impl {
    HMODULE hD3d12 = nullptr;
    HMODULE hDxgi = nullptr;
    bool available = false;
    std::string err;

    ComPtr<ID3D12Device5> device;
    ComPtr<ID3D12CommandQueue> queue;
    ComPtr<ID3D12CommandAllocator> cmdAlloc;
    ComPtr<ID3D12GraphicsCommandList4> cmdList;
    ComPtr<ID3D12CommandAllocator> fgCmdAlloc;
    ComPtr<ID3D12GraphicsCommandList> fgCmdList;
    ComPtr<ID3D12Fence> fence;
    HANDLE fenceEvent = nullptr;
    uint64_t fenceVal = 0;
    uint64_t fgInFlightFenceVal = 0;

    ComPtr<ID3D12DescriptorHeap> descHeap;
    uint32_t descSize = 0;

    ComPtr<ID3D12RootSignature> ptRootSig;
    ComPtr<ID3D12PipelineState> ptPso;
    ComPtr<ID3D12RootSignature> pickRoot;
    ComPtr<ID3D12PipelineState> pickPso;
    ComPtr<ID3D12Resource> pickOutput, pickReadback;
    bool pickInitTried = false;
    // A single ASS node can own many TLAS slots (chunks, opaque and cutout).
    std::vector<int> pickOwners;
    // Optional single-sample GPU wavefront path. The normal PT root
    // signature and progressive editor pipeline remain independent.
    struct Wavefront {
        ComPtr<ID3D12RootSignature> root;
        ComPtr<ID3D12PipelineState> pso[12];
        ComPtr<ID3D12CommandSignature> dispatch;
        ComPtr<ID3D12Resource> args, probe;
        // 14 bounces + 10 crossings, 7 work and 7 scheduler intervals per iteration.
        static constexpr unsigned maxStamps=3+24*16;
        ComPtr<ID3D12QueryHeap> queries;
        ComPtr<ID3D12Resource> ticks;
        UINT64 frequency=0;
        unsigned stamps=0;
        uint8_t stage[maxStamps]{}, iteration[maxStamps]{};
        ComPtr<ID3D12Resource> buffers[6];
        uint32_t capacity=0, bank=0, mode=0, width=0, height=0, lights=0;
        uint64_t view=0, lighting=0;
        double time=0;
        bool valid=false, failed=false;
    } wave;

    struct PsoCompileJob {
        std::string label;
        std::string path;
        ID3D12RootSignature* rootSig = nullptr;
        ComPtr<ID3D12PipelineState>* dst = nullptr;
        std::vector<uint8_t> preloadedDxil;
        bool optional = false;
        bool ok = false;
    };

    std::atomic<bool> compileActive{ false };
    std::atomic<uint32_t> compileDone{ 0 };
    std::atomic<uint32_t> compileTotal{ 0 };
    std::atomic<uint32_t> compileThreads{ 0 };
    mutable std::mutex compileStageMutex;
    std::string compileStageName;

    RtxCompileProgress getCompileProgress() const {
        RtxCompileProgress p;
        p.active = compileActive.load(std::memory_order_acquire);
        p.done = compileDone.load(std::memory_order_acquire);
        p.total = compileTotal.load(std::memory_order_acquire);
        p.threads = compileThreads.load(std::memory_order_acquire);
        std::lock_guard<std::mutex> lk(compileStageMutex);
        p.currentShader = compileStageName;
        return p;
    }

    static std::wstring getPsoCacheDir() {
        wchar_t base[MAX_PATH] = {};
        DWORD n = GetEnvironmentVariableW(L"LOCALAPPDATA", base, MAX_PATH);
        if (n == 0 || n >= MAX_PATH) return {};
        std::wstring d1 = std::wstring(base, n) + L"\\ReaPencil";
        CreateDirectoryW(d1.c_str(), nullptr);
        std::wstring d2 = d1 + L"\\pso_cache";
        CreateDirectoryW(d2.c_str(), nullptr);
        return d2;
    }

    static uint64_t hashPsoKey(const uint8_t* bytes, size_t len, const std::string& label, uint32_t vendorId, uint32_t deviceId) {
        uint64_t h = 14695981039346656037ULL;
        auto mix = [&](const void* p, size_t n) {
            const uint8_t* u = static_cast<const uint8_t*>(p);
            for (size_t i = 0; i < n; ++i) {
                h ^= static_cast<uint64_t>(u[i]);
                h *= 1099511628211ULL;
            }
        };
        mix(bytes, len);
        mix(label.data(), label.size());
        mix(&vendorId, sizeof(vendorId));
        mix(&deviceId, sizeof(deviceId));
        return h;
    }

    static bool readWideFile(const std::wstring& path, std::vector<uint8_t>& out, size_t maxBytes = 64u * 1024u * 1024u) {
        out.clear();
        HANDLE fh = CreateFileW(path.c_str(), GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
        if (fh == INVALID_HANDLE_VALUE) return false;
        LARGE_INTEGER sz = {};
        bool ok = false;
        if (GetFileSizeEx(fh, &sz) && sz.QuadPart > 0 && static_cast<uint64_t>(sz.QuadPart) <= maxBytes) {
            out.resize(static_cast<size_t>(sz.QuadPart));
            size_t off = 0;
            ok = true;
            while (off < out.size()) {
                DWORD chunk = static_cast<DWORD>(std::min<size_t>(out.size() - off, 1u << 24));
                DWORD got = 0;
                if (!ReadFile(fh, out.data() + off, chunk, &got, nullptr) || got == 0) {
                    ok = false;
                    break;
                }
                off += got;
            }
        }
        CloseHandle(fh);
        if (!ok) out.clear();
        return ok;
    }

    static void writeWideFileAtomic(const std::wstring& path, const void* data, size_t len) {
        if (!data || len == 0 || path.empty()) return;
        wchar_t suffix[64];
        swprintf_s(suffix, L".tmp.%lu.%lu", GetCurrentProcessId(), GetCurrentThreadId());
        std::wstring tmpPath = path + suffix;
        HANDLE fh = CreateFileW(tmpPath.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
        if (fh == INVALID_HANDLE_VALUE) return;
        const uint8_t* p = static_cast<const uint8_t*>(data);
        size_t off = 0;
        bool ok = true;
        while (off < len) {
            DWORD chunk = static_cast<DWORD>(std::min<size_t>(len - off, 1u << 24));
            DWORD wrote = 0;
            if (!WriteFile(fh, p + off, chunk, &wrote, nullptr) || wrote != chunk) {
                ok = false;
                break;
            }
            off += wrote;
        }
        CloseHandle(fh);
        if (ok) {
            if (!MoveFileExW(tmpPath.c_str(), path.c_str(), MOVEFILE_REPLACE_EXISTING)) {
                DeleteFileW(tmpPath.c_str());
            }
        } else {
            DeleteFileW(tmpPath.c_str());
        }
    }

    void compilePsoBatch(std::vector<PsoCompileJob>& jobs) {
        if (jobs.empty() || !device) return;
        const uint32_t total = static_cast<uint32_t>(jobs.size());
        const uint32_t hw = std::max(1u, std::thread::hardware_concurrency());
        const uint32_t workers = std::min<uint32_t>(total, std::clamp(hw, 2u, 8u));
        const std::wstring cacheDir = getPsoCacheDir();

        std::vector<uint8_t> inFlight(jobs.size(), 0u);
        auto refreshStage = [&]() {
            std::string picked;
            for (size_t i = 0; i < jobs.size(); ++i) {
                if (inFlight[i]) {
                    picked = jobs[i].label;
                    break;
                }
            }
            if (!picked.empty()) {
                compileStageName = picked;
            }
        };

        compileDone.store(0u, std::memory_order_release);
        compileTotal.store(total, std::memory_order_release);
        compileThreads.store(workers, std::memory_order_release);
        {
            std::lock_guard<std::mutex> lk(compileStageMutex);
            compileStageName = jobs[0].label;
        }
        compileActive.store(true, std::memory_order_release);

        std::atomic<size_t> nextIdx{ 0u };
        auto workerFn = [&]() {
            for (;;) {
                const size_t idx = nextIdx.fetch_add(1u, std::memory_order_relaxed);
                if (idx >= jobs.size()) break;
                auto& job = jobs[idx];
                {
                    std::lock_guard<std::mutex> lk(compileStageMutex);
                    inFlight[idx] = 1u;
                    refreshStage();
                }
                std::vector<uint8_t> localDxil;
                const uint8_t* bytes = nullptr;
                size_t byteLen = 0;
                if (!job.preloadedDxil.empty()) {
                    bytes = job.preloadedDxil.data();
                    byteLen = job.preloadedDxil.size();
                } else if (!job.path.empty() && readBinaryFile(job.path, localDxil) && !localDxil.empty()) {
                    bytes = localDxil.data();
                    byteLen = localDxil.size();
                }
                if (bytes && byteLen > 0 && job.rootSig && job.dst) {
                    D3D12_COMPUTE_PIPELINE_STATE_DESC desc = {};
                    desc.pRootSignature = job.rootSig;
                    desc.CS.pShaderBytecode = bytes;
                    desc.CS.BytecodeLength = byteLen;

                    std::wstring cachePath;
                    std::vector<uint8_t> cachedBlob;
                    if (!cacheDir.empty()) {
                        const uint64_t kh = hashPsoKey(bytes, byteLen, job.label, gpuInfo.vendorId, gpuInfo.deviceId);
                        wchar_t fname[192];
                        std::wstring wlabel(job.label.begin(), job.label.end());
                        swprintf_s(fname, L"%ls_%04x_%04x_%016llx.pso",
                            wlabel.c_str(), gpuInfo.vendorId, gpuInfo.deviceId, static_cast<unsigned long long>(kh));
                        cachePath = cacheDir + L"\\" + fname;
                        readWideFile(cachePath, cachedBlob);
                    }

                    ComPtr<ID3D12PipelineState> built;
                    bool cacheHit = false;
                    if (!cachedBlob.empty()) {
                        desc.CachedPSO.pCachedBlob = cachedBlob.data();
                        desc.CachedPSO.CachedBlobSizeInBytes = cachedBlob.size();
                        if (SUCCEEDED(device->CreateComputePipelineState(&desc, IID_PPV_ARGS(&built)))) {
                            cacheHit = true;
                        } else {
                            desc.CachedPSO.pCachedBlob = nullptr;
                            desc.CachedPSO.CachedBlobSizeInBytes = 0;
                            built.Reset();
                        }
                    }
                    if (!cacheHit && SUCCEEDED(device->CreateComputePipelineState(&desc, IID_PPV_ARGS(&built)))) {
                        if (!cachePath.empty()) {
                            ComPtr<ID3DBlob> blob;
                            if (SUCCEEDED(built->GetCachedBlob(&blob)) && blob && blob->GetBufferSize() > 0) {
                                writeWideFileAtomic(cachePath, blob->GetBufferPointer(), blob->GetBufferSize());
                            }
                        }
                    }
                    if (built) {
                        *job.dst = std::move(built);
                        job.ok = true;
                    }
                }
                compileDone.fetch_add(1u, std::memory_order_release);
                {
                    std::lock_guard<std::mutex> lk(compileStageMutex);
                    inFlight[idx] = 0u;
                    refreshStage();
                }
            }
        };

        std::vector<std::thread> pool;
        pool.reserve(workers > 1u ? workers - 1u : 0u);
        for (uint32_t t = 1u; t < workers; ++t) {
            pool.emplace_back(workerFn);
        }
        workerFn();
        for (auto& th : pool) {
            if (th.joinable()) th.join();
        }
        compileActive.store(false, std::memory_order_release);
    }

    static constexpr const char* kWaveStageNames[12] = {
        "Generate","Intersect","Shade","Light","Resolve","Schedule",
        "Volume","Shadow","Scatter","Subsurface","GroupPaths","VolumeUniform"
    };

    bool prepareWave(uint32_t pixels) {
        if (!wave.root || wave.failed || !pixels || pixels>65535u*64u) return false;
        if (!wave.pso[0]) {
            static constexpr unsigned kOrder[12] = {2,3,6,11,8,9,7,1,0,4,5,10};
            std::vector<PsoCompileJob> wJobs;
            wJobs.reserve(12);
            for (unsigned idx : kOrder) {
                PsoCompileJob j;
                j.label = std::string("wave") + kWaveStageNames[idx];
                j.path = cachedShaderDir + "/wave" + kWaveStageNames[idx] + ".dxil";
                j.rootSig = wave.root.Get();
                j.dst = &wave.pso[idx];
                j.optional = (idx == 11u);
                wJobs.push_back(std::move(j));
            }
            compilePsoBatch(wJobs);
            for (const auto& j : wJobs) {
                if (!j.optional && !j.ok) {
                    wave.failed = true;
                    break;
                }
            }
            if (wave.failed) return false;
        }
        if (wave.capacity>=pixels) return true;
        wave.valid=false;
        for(auto& buf : wave.buffers) buf.Reset();
        wave.capacity=0;
        DXGI_QUERY_VIDEO_MEMORY_INFO mem{};
        if (!budgetAdapter || FAILED(budgetAdapter->QueryVideoMemoryInfo(
            0,DXGI_MEMORY_SEGMENT_GROUP_LOCAL,&mem)) ||
            mem.CurrentUsage + uint64_t(pixels)*1536 + (2048ull<<20) > mem.Budget) return false;
        // Six single-entry queues + up to nine direct-light rays per
        // pixel. ShadowWork is 44 bytes. Keep the ten-word header separate.
        constexpr uint64_t bytes[] = {496,112,208,15*4,256,9*44};
        auto heap=makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
        for (unsigned i=0;i<6;++i) {
            auto desc=makeBufferDesc(bytes[i]*pixels+64,D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
            if (FAILED(device->CreateCommittedResource(&heap,D3D12_HEAP_FLAG_NONE,&desc,
                    D3D12_RESOURCE_STATE_UNORDERED_ACCESS,nullptr,IID_PPV_ARGS(&wave.buffers[i])))){
                for(auto& buf : wave.buffers) buf.Reset();
                return false;
            }
        }
        wave.capacity=pixels;
        return true;
    }
    void dispatchWave(const RtxFrameParams& params,const FrameCBData& cb,const std::vector<RtxLight>& lights,uint32_t gx,uint32_t gy) {
        const uint32_t mode=params.waveMode;
        const bool valid=wave.valid && wave.mode==mode && wave.width==cb.width &&
            wave.height==cb.height && wave.view==params.cameraViewId && wave.lights==cb.lightCount &&
            std::abs(params.waveTime-wave.time-1.0)<1e-5 && hasPrevFrame && !dlssResetPending;
        constexpr size_t probeSize=8192*120;
        if(wave.probe && valid && cb.width*cb.height>=8192){
            D3D12_RANGE range={0,probeSize+12};
            void* raw=nullptr;
            if(SUCCEEDED(wave.probe->Map(0,&range,&raw))){
                auto f=static_cast<const float*>(raw);
                unsigned direct=0, indirect=0, d=0, g=0;
                for(int i=0;mode>1 && i<8192;++i){
                    d+=f[i*30+9]>0.f;
                    g+=f[i*30+17]>0.f;
                    direct+=f[i*30+9]>1.f;
                    indirect+=f[i*30+17]>1.f;
                }
                auto counts=static_cast<const uint32_t*>(raw)+probeSize/4;
                for(unsigned q=0;q<3;++q) waveQueueCounts[q].store(counts[q]);
                waveSamples.store(d | (g<<16));
                waveReuse.store(direct | (indirect<<16));
                D3D12_RANGE empty={0,0};
                wave.probe->Unmap(0,&empty);
            }
        }else {
            waveReuse.store(0);
            waveSamples.store(0);
            for(auto& count:waveQueueCounts) count.store(0);
        }
        // renderFrame has already waited for the previous command allocator.
        // No per-stage fence, flushing or CPU/GPU synchronization here.
        const bool timed=wave.queries && waveTiming.load() && cb.maxBounces<=14;
        if(wave.stamps>1 && timed){
            D3D12_RANGE range{0,wave.stamps*sizeof(UINT64)};
            void* raw=nullptr;
            if(SUCCEEDED(wave.ticks->Map(0,&range,&raw))){
                const auto ts=static_cast<const UINT64*>(raw);
                UINT64 sums[25][10]{};
                for(unsigned j=1;j<wave.stamps;++j){
                    const auto delta=ts[j]-ts[j-1];
                    sums[wave.iteration[j]][wave.stage[j]]+=delta;
                    sums[24][wave.stage[j]]+=delta;
                }
                D3D12_RANGE empty{0,0};
                wave.ticks->Unmap(0,&empty);
                for(unsigned i=0;i<25;++i) for(unsigned s=0;s<10;++s)
                    waveGpuNs[i][s].store(static_cast<unsigned>(std::min(4294967295.0,
                        double(sums[i][s])*1e9/double(wave.frequency)+0.5)));
            }
        }
        wave.stamps=0;
        auto stamp=[&](unsigned stage,unsigned iteration){
            if(!timed)return;
            const auto j=wave.stamps++;
            wave.stage[j]=static_cast<uint8_t>(stage);
            wave.iteration[j]=static_cast<uint8_t>(iteration);
            cmdList->EndQuery(wave.queries.Get(),D3D12_QUERY_TYPE_TIMESTAMP,j);
        };
        wave.bank^=1;
        constexpr auto uavState=D3D12_RESOURCE_STATE_UNORDERED_ACCESS;
        constexpr auto indirectState=D3D12_RESOURCE_STATE_INDIRECT_ARGUMENT;
        cmdList->SetComputeRootUnorderedAccessView(11,wave.args->GetGPUVirtualAddress());
        cmdList->SetComputeRootUnorderedAccessView(12,wave.buffers[5]->GetGPUVirtualAddress());
        for(unsigned i=0;i<5;++i)
            cmdList->SetComputeRootUnorderedAccessView(5+i,wave.buffers[i]->GetGPUVirtualAddress());
        const bool useUniform = cb.volFogMode==0 && !hasMappedVolume &&
            wave.pso[11] && uniformVolumeEnabled.load();
        uniformVolumeActive.store(useUniform);
        uint32_t quadMask=0;
        if(cb.lightCount<=32u){
            for(uint32_t i=0;i<cb.lightCount;++i)
                if(lights[i].type==3u)quadMask|=1u<<i;
        }
        auto run=[&](unsigned stage,unsigned iteration,bool screen){
            // DI samples are re-evaluated against current lights. GI carries
            // radiance, so only reuse it with unchanged lighting.
            const uint32_t reuse=valid ? (wave.lighting==params.waveLighting ? 3u:1u):0u;
            // Stage 2 (Shade) never samples reservoirs. Pass the area-light
            // candidate mask in its fourth root constant.
            uint32_t data[]={iteration,mode-1,wave.bank,stage==2 ? quadMask:reuse};
            cmdList->SetComputeRoot32BitConstants(10,4,data,0);
            cmdList->SetPipelineState(wave.pso[stage==6 && useUniform ? 11 : stage].Get());
            if(screen) cmdList->Dispatch(gx,gy,1);
            else cmdList->ExecuteIndirect(wave.dispatch.Get(),1,wave.args.Get(),0,nullptr,0);
            auto uav=makeUavBarrier(nullptr);
            cmdList->ResourceBarrier(1,&uav);
        };
        auto transitionArgs=[&](bool ready){
            auto barrier=makeTransition(wave.args.Get(),ready ? uavState:indirectState,ready ? indirectState:uavState);
            cmdList->ResourceBarrier(1,&barrier);
        };
        auto schedule=[&](uint32_t q){
            cmdList->SetComputeRoot32BitConstant(10,q,0);
            cmdList->SetPipelineState(wave.pso[5].Get());
            cmdList->Dispatch(1,1,1);
            auto barrier=makeUavBarrier(wave.buffers[3].Get());
            cmdList->ResourceBarrier(1,&barrier);
            transitionArgs(true);
        };
        const unsigned grouping=groupMask.load();
        auto consume=[&](unsigned queueId,unsigned stage,unsigned iteration){
            schedule(queueId);
            stamp(5,iteration);
            // Include the cost of grouping in the consuming stage's timing.
            if((iteration || (grouping&4u)) &&
               ((queueId==4 && (grouping&1u)) || (queueId==3 && (grouping&2u))))
                run(10,queueId,false);
            run(stage,iteration,false);
            transitionArgs(false);
            stamp(stage,iteration);
        };
        stamp(0,0);
        run(0,0,true);
        stamp(0,0);
        for(uint32_t i=0;i<cb.maxBounces+10;++i){
            consume(i&1u,1,i); // Intersect, partition by medium membership
            if(i && (cb.sceneFlags & 256u) && cb.skyIntensity>0 && (cb.skyCameraVis & 2u))
                consume(6,7,i); // BSDF sky visibility before Shade, reuse queue 6
            consume(3,6,i);   // Volume -> surface or continuation
            consume(4,2,i);   // Shade -> material records
            consume(2,3,i);   // Light -> independent shadow rays
            consume(6,7,i);   // Shadow -> visibility-weighted slots
            consume(2,8,i);   // Scatter gathers the same material records
            consume(5,9,i);   // Subsurface -> continuation
        }
        run(4,0,true);
        stamp(4,0);
        if(timed)cmdList->ResolveQueryData(wave.queries.Get(),D3D12_QUERY_TYPE_TIMESTAMP,
            0,wave.stamps,wave.ticks.Get(),0);
        if(wave.probe && cb.width*cb.height>=8192){
            auto counters=wave.buffers[3].Get();
            auto before=makeTransition(counters,uavState,D3D12_RESOURCE_STATE_COPY_SOURCE);
            cmdList->ResourceBarrier(1,&before);
            cmdList->CopyBufferRegion(wave.probe.Get(),probeSize,counters,7*4,12);
            auto after=makeTransition(counters,D3D12_RESOURCE_STATE_COPY_SOURCE,uavState);
            cmdList->ResourceBarrier(1,&after);
        }
        if(wave.probe && mode>1 && cb.width*cb.height>=8192){
            auto history=wave.buffers[4].Get();
            auto toCopy=makeTransition(history,uavState,D3D12_RESOURCE_STATE_COPY_SOURCE);
            cmdList->ResourceBarrier(1,&toCopy);
            auto offset=(uint64_t(wave.bank)*cb.width*cb.height+cb.width*cb.height/2-4096)*120;
            cmdList->CopyBufferRegion(wave.probe.Get(),0,history,offset,probeSize);
            auto restore=makeTransition(history,D3D12_RESOURCE_STATE_COPY_SOURCE,uavState);
            cmdList->ResourceBarrier(1,&restore);
        }
        wave.valid=true; wave.mode=mode; wave.width=cb.width; wave.height=cb.height;
        wave.lighting=params.waveLighting;
        wave.lights=cb.lightCount;wave.view=params.cameraViewId;wave.time=params.waveTime;
        ++wavePasses;
        waveStats.store(mode | (valid ? 256u:0u));
    }
    ComPtr<ID3D12RootSignature> denoiseRootSig;
    ComPtr<ID3D12PipelineState> denoisePso;
    ComPtr<ID3D12RootSignature> oslRootSig;
    ComPtr<ID3D12PipelineState> oslPso;
    ComPtr<ID3D12PipelineState> oslJitPso;
    uint64_t oslJitKey = 0ull;

    // Constant & Light buffers (UPLOAD heap, persistently mapped)
    ComPtr<ID3D12Resource> frameCbBuf;
    uint8_t* frameCbPtr = nullptr;
    ComPtr<ID3D12Resource> denoiseCbBuf; // 4 slots x 256B
    uint8_t* denoiseCbPtr = nullptr;
    ComPtr<ID3D12Resource> lightBuf;
    uint8_t* lightBufPtr = nullptr;
    ComPtr<ID3D12Resource> lightLinkBuf;
    uint8_t* lightLinkBufPtr = nullptr;
    ComPtr<ID3D12Resource> lightBlockerBuf;
    uint8_t* lightBlockerBufPtr = nullptr;
    ComPtr<ID3D12Resource> projLayerBuf;
    uint8_t* projLayerBufPtr = nullptr;
    ComPtr<ID3D12Resource> toonDataBuf;
    uint8_t* toonDataBufPtr = nullptr;
    ComPtr<ID3D12Resource> meshLightTriBuf;
    uint8_t* meshLightTriBufPtr = nullptr;
    uint32_t meshLightTriCap = 0;
    uint64_t lastMeshLightTriHash = 0;
    ComPtr<ID3D12Resource> udimSetBuf;
    uint8_t* udimSetBufPtr = nullptr;
    ComPtr<ID3D12Resource> udimTileMapBuf;
    uint8_t* udimTileMapBufPtr = nullptr;
    uint64_t lastUdimTableHash = 0;

    // General GPU OSL VM & per-object transform buffers (UPLOAD heap, dynamically grown)
    ComPtr<ID3D12Resource> oslInstrBuf;
    uint8_t* oslInstrPtr = nullptr;
    uint32_t oslInstrCap = 0;
    ComPtr<ID3D12Resource> oslConstBuf;
    uint8_t* oslConstPtr = nullptr;
    uint32_t oslConstCap = 0;
    ComPtr<ID3D12Resource> oslParamBuf;
    uint8_t* oslParamPtr = nullptr;
    uint32_t oslParamCap = 0;
    ComPtr<ID3D12Resource> oslProbeBuf;
    uint8_t* oslProbePtr = nullptr;
    uint32_t oslProbeCap = 0;
    ComPtr<ID3D12Resource> oslStageBuf;
    uint8_t* oslStagePtr = nullptr;
    uint32_t oslStageCap = 0;
    ComPtr<ID3D12Resource> oslBindingBuf;
    uint8_t* oslBindingPtr = nullptr;
    uint32_t oslBindingCap = 0;
    uint32_t oslBindingCount = 0;
    uint64_t lastOslDataHash = 0;
    ComPtr<ID3D12Resource> objInvWorldBuf;
    float* objInvWorldPtr = nullptr;
    ComPtr<ID3D12Resource> objToWorldBuf;
    float* objToWorldPtr = nullptr;
    uint32_t objTransformCap = 0;
    uint64_t lastObjTransformHash = 0;

    // Scene geometry & BVH (Static + Dynamic ALLOW_UPDATE BLASes)
    struct DynBlasRecord {
        ComPtr<ID3D12Resource> blas;
        uint64_t byteOffset = 0;
        uint32_t objectId = 0;
        uint32_t firstIndex = 0;
        uint32_t indexCount = 0;
        uint32_t blasVertexCount = 0;
        uint32_t minVert = 0;
        uint32_t maxVert = 0;
        uint32_t tlasSlotIdx = 0;
        bool opaque = true;
        bool updatable = true;
    };
    ComPtr<ID3D12Resource> vbBuf;
    // Two independent resources. Keep both SRV FirstElement and byte offsets
    // below their DX12 limits, including copies which straddle the split.
    ComPtr<ID3D12Resource> vbHigh;
    static constexpr uint32_t kHighStart = 2u * kVertexPageSize;
    static_assert(kHighStart == (1u << 27));
    ComPtr<ID3D12Resource> ibBuf;
    ComPtr<ID3D12Resource> triMatBuf;
    ComPtr<ID3D12Resource> matBuf;
    ComPtr<ID3D12Resource> prevDynVbBuf;       // DEFAULT copy of vbBuf[dynVertStart .. vbCapVerts) from previous frame
    ComPtr<ID3D12Resource> dummyPrevVertBuf;   // 1-element fallback SRV when prevDynVbBuf is empty
    uint32_t prevDynVbCap = 0;
    bool dynLayoutRendered = false;
    bool ovLayoutRendered = false;
    bool instLayoutRendered = false;
    uint32_t totalVertCount = 0;
    uint32_t staticVertCount = 0;
    uint32_t dynVertCount = 0;
    uint32_t dynVertStart = 0;
    uint32_t dynIdxStart = 0;
    uint32_t dynTriStart = 0;
    uint32_t dynVertCap = 0;
    uint32_t dynIdxCap = 0;
    uint32_t dynTriCap = 0;
    uint32_t dynVbStagingCap = 0;
    uint64_t dynBlasScratchCap = 0;
    uint32_t vbCapVerts = 0;
    uint32_t ibCapIndices = 0;
    uint32_t tmCapTris = 0;
    uint32_t matCapCount = 0;
    uint32_t overlayVertStart = 0;
    uint32_t overlayIdxStart = 0;
    uint32_t overlayTriStart = 0;
    uint32_t overlayVertCount = 0;
    uint32_t ovVbStagingCap = 0;
    uint32_t ovIbStagingCap = 0;
    uint32_t ovTmStagingCap = 0;
    uint64_t ovBlasScratchCap = 0;
    std::vector<ComPtr<ID3D12Resource>> blasList;
    std::vector<DynBlasRecord> staticBlasRecords;
    std::vector<uint8_t> absentStaticObjects;
    ComPtr<ID3D12Resource> staticBlasScratch;
    std::vector<D3D12_RAYTRACING_INSTANCE_DESC> staticTlasInstances;
    std::vector<uint32_t> staticTlasFirstTri;
    std::vector<D3D12_RAYTRACING_INSTANCE_DESC> dynTlasInstances;
    std::vector<uint32_t> dynTlasFirstTri;
    std::vector<ComPtr<ID3D12Resource>> overlayBlasList;
    std::vector<DynBlasRecord> overlayBlasRecords;
    std::vector<D3D12_RAYTRACING_INSTANCE_DESC> overlayTlasInstances;
    std::vector<uint32_t> overlayTlasFirstTri;
    std::vector<DynBlasRecord> dynBlasRecords;
    ComPtr<ID3D12Resource> dynVbStaging;
    uint8_t* dynVbStagingPtr = nullptr;
    ComPtr<ID3D12Resource> dynBlasScratch;
    ComPtr<ID3D12Resource> ovVbStaging;
    uint8_t* ovVbStagingPtr = nullptr;
    ComPtr<ID3D12Resource> ovIbStaging;
    uint8_t* ovIbStagingPtr = nullptr;
    ComPtr<ID3D12Resource> ovTmStaging;
    uint8_t* ovTmStagingPtr = nullptr;
    ComPtr<ID3D12Resource> ovBlasScratch;
    ComPtr<ID3D12Resource> matStagingBuf;
    uint8_t* matStagingPtr = nullptr;
    uint32_t matStagingCap = 0;
    bool pendingMatUpload = false;
    uint32_t pendingMatCount = 0;
    // Cache only the evaluated dynamic stream. BLAS refit and previous-frame
    // motion vectors still run on hits, exactly as for ordinary deformation.
    struct PlaybackSlot {
        uint64_t key;
        ComPtr<ID3D12Resource> vertices;
    };
    ComPtr<IDXGIAdapter3> budgetAdapter;
    std::vector<PlaybackSlot> playbackSlots;
    int pendingPlaybackSlot = -1;
    bool pendingPlaybackFill = false;
    uint64_t playbackFrameBytes = 0, playbackLimit = 0, playbackHeadroom = 0;
    uint32_t playbackHits = 0, playbackMisses = 0;
    bool playbackAllocationFailed = false;
    bool pendingDynRefit = false;
    bool pendingInstTlas = false;
    bool pendingDynUvOnly = false;
    uint32_t pendingDynStart = 0;
    uint32_t pendingDynCount = 0;
    bool pendingOvRefit = false;
    bool pendingOvUvOnly = false;
    uint32_t pendingOvStart = 0;
    uint32_t pendingOvCount = 0;
    struct StaticUvPatch {
        uint32_t firstVert = 0;
        std::vector<RtxVertex> verts;
    };
    std::vector<StaticUvPatch> pendingStaticUvPatches;
    ComPtr<ID3D12Resource> staticUvStaging;
    uint8_t* staticUvStagingPtr = nullptr;
    uint32_t staticUvStagingCap = 0;
    bool hasAnyNonOpaqueOrTrans = true;
    bool hasNonShadowCasters = false;
    bool hasMappedVolume = true;
    bool hasAnyVolumeMesh = false;
    struct InstMeshPart {
        uint64_t blasGpuVA = 0;
        uint32_t firstTri = 0;
        bool opaque = true;
    };
    ComPtr<ID3D12Resource> tlasInstUpload;
    uint8_t* tlasInstUploadPtr = nullptr;
    ComPtr<ID3D12Resource> instanceFirstTriBuf;
    uint32_t* instanceFirstTriPtr = nullptr;
    ComPtr<ID3D12Resource> prevInstanceWorldBuf; // UPLOAD buffer of previous-frame float[12] row-major 3x4 transforms (t18)
    float* prevInstanceWorldPtr = nullptr;
    std::vector<std::array<float, 12>> curInstWorlds;
    std::vector<uint32_t> curInstFirstTris;
    std::vector<std::array<float, 12>> lastRenderedInstWorlds;
    std::vector<uint32_t> lastRenderedInstFirstTris;
    ComPtr<ID3D12Resource> tlasScratch;
    uint32_t tlasInstanceCount = 0;
    uint32_t tlasInstCapacity = 0;
    uint64_t tlasBufCapacity = 0;
    uint64_t tlasScratchCapacity = 0;
    bool tlasSupportsRefit = false;
    uint32_t tlasRefitCount = 0;
    bool dynStagingSeeded = false;
    bool ovStagingSeeded = false;
    ComPtr<ID3D12Resource> tlasBuf;
    std::vector<D3D12_RAYTRACING_INSTANCE_DESC> baseTlasInstances;
    std::vector<uint32_t> baseTlasFirstTri;
    std::vector<std::vector<InstMeshPart>> instMeshParts;
    bool hasScene = false;

    // Material textures (bindless, persistently cached by revision across geometry updates!)
    ComPtr<ID3D12Resource> dummyTex;
    std::vector<ComPtr<ID3D12Resource>> matTextures;
    std::vector<uint64_t> matTexRevs;

    // SkyDome HDRI + 2D Importance Sampling CDF
    ComPtr<ID3D12Resource> skyEnvTex;
    ComPtr<ID3D12Resource> skyMargBuf;
    ComPtr<ID3D12Resource> skyCondBuf;
    uint32_t skyWidth = 0;
    uint32_t skyHeight = 0;
    float skyTotalFlux = 0.0f;

    // 2-Slot Render Target Cache (zero-allocation instant switch between 100% full-res and 50% dynamic-res!)
    struct RtSlot {
        uint32_t w = 0;
        uint32_t h = 0;
        ComPtr<ID3D12Resource> accumTex;         // RGBA32F (diffuse + indirect + emission)
        ComPtr<ID3D12Resource> accumSpecTex;     // RGBA32F (primary glossy specular + coat)
        ComPtr<ID3D12Resource> albedoTex;        // RGBA16F (rgb=albedo, a=roughness)
        ComPtr<ID3D12Resource> normDepthTex;     // RGBA32F
        ComPtr<ID3D12Resource> ndcDepthTex;      // R32F (strict [0,1] HW NDC depth for DLSS / DLSS-RR)
        ComPtr<ID3D12Resource> compDepthTex;     // R32F (composite sentinel: [0..1]=geom, 2.0=sky, 3.0=miss)
        ComPtr<ID3D12Resource> motionVecTex;     // RG16F (2D screen-space motion vectors for DLSS)
        ComPtr<ID3D12Resource> rrDiffAlbedoTex;  // RGBA16F (DLSS-RR diffuse albedo, 0 for metals)
        ComPtr<ID3D12Resource> rrSpecAlbedoTex;  // RGBA16F (DLSS-RR EnvBRDF specular albedo)
        ComPtr<ID3D12Resource> rrNormRoughTex;   // RGBA16F (DLSS-RR xyz=worldNormal, w=linearRoughness)
        ComPtr<ID3D12Resource> rrSpecHitDistTex; // R16F (DLSS-RR primary specular bounce hit distance)
        ComPtr<ID3D12Resource> pingTex;          // RGBA16F
        ComPtr<ID3D12Resource> pongTex;          // RGBA16F
        ComPtr<ID3D12Resource> specPingTex;      // RGBA16F
        ComPtr<ID3D12Resource> specPongTex;      // RGBA16F
        ComPtr<ID3D12Resource> accumVolTex;      // RGBA32F (rgb=volumetric inscatter, a=transmittance)
        ComPtr<ID3D12Resource> volPingTex;       // RGBA16F
        ComPtr<ID3D12Resource> volPongTex;       // RGBA16F
        ComPtr<ID3D12Resource> volHistoryTex;    // RGBA16F (previous-frame pre-spatial temporal volFog history, SRV at rest)
        ComPtr<ID3D12Resource> prevNormDepthTex; // RGBA32F (previous-frame normal + linearDepth for disocclusion, SRV at rest)
        ComPtr<ID3D12Resource> oslBaseLitTex;    // RGBA16F (rgb=baseColor, a=litScale or <0 if non-OSL; UAV at rest)
        ComPtr<ID3D12Resource> oslNormRoughTex;  // RGBA16F (xyz=shadingNormal, w=roughness; UAV at rest)
        ComPtr<ID3D12Resource> oslEmitMetalTex;  // RGBA16F (rgb=emission, a=metalness; UAV at rest)
        bool hasVolHistory = false;
        bool oslValid = false;
        ComPtr<ID3D12Resource> colorReadback;
        ComPtr<ID3D12Resource> depthReadback;
        ComPtr<ID3D12Resource> albedoReadback;
        ComPtr<ID3D12Resource> normDepthReadback;
        ComPtr<ID3D12Resource> volReadback;
        uint8_t* colorReadbackPtr = nullptr;
        uint8_t* depthReadbackPtr = nullptr;
        uint8_t* volReadbackPtr = nullptr;
        uint32_t colorRowPitch = 0;
        uint32_t depthRowPitch = 0;
        uint32_t normDepthRowPitch = 0;

        void reset() {
            w = 0; h = 0;
            if (colorReadback && colorReadbackPtr) { D3D12_RANGE wr = { 0, 0 }; colorReadback->Unmap(0, &wr); colorReadbackPtr = nullptr; }
            if (depthReadback && depthReadbackPtr) { D3D12_RANGE wr = { 0, 0 }; depthReadback->Unmap(0, &wr); depthReadbackPtr = nullptr; }
            if (volReadback && volReadbackPtr) { D3D12_RANGE wr = { 0, 0 }; volReadback->Unmap(0, &wr); volReadbackPtr = nullptr; }
            accumTex.Reset(); accumSpecTex.Reset(); albedoTex.Reset();
            normDepthTex.Reset(); ndcDepthTex.Reset(); compDepthTex.Reset(); motionVecTex.Reset();
            rrDiffAlbedoTex.Reset(); rrSpecAlbedoTex.Reset();
            rrNormRoughTex.Reset(); rrSpecHitDistTex.Reset();
            pingTex.Reset(); pongTex.Reset(); specPingTex.Reset(); specPongTex.Reset();
            accumVolTex.Reset(); volPingTex.Reset(); volPongTex.Reset();
            volHistoryTex.Reset(); prevNormDepthTex.Reset(); hasVolHistory = false;
            oslBaseLitTex.Reset(); oslNormRoughTex.Reset(); oslEmitMetalTex.Reset();
            oslValid = false;
            colorReadback.Reset(); depthReadback.Reset();
            albedoReadback.Reset(); normDepthReadback.Reset(); volReadback.Reset();
            colorRowPitch = depthRowPitch = normDepthRowPitch = 0;
        }
    };
    RtSlot rtSlots[2];
    int activeRtSlot = -1;
    std::vector<uint16_t> hostColorRgba16f;
    std::vector<uint16_t> hostDisplayColorRgba16f;
    std::vector<float> hostDepth32f;
    std::vector<uint16_t> hostAlbedoRgba16f;
    std::vector<float> hostNormDepthRgba32f;
    std::vector<uint16_t> hostVolFogRgba16f;

    // Hybrid AI Denoiser (Intel OIDN 2.x CUDA/CPU — lazily initialized only if OIDN mode is actually used!)
    OidnBackend oidn;
    std::string cachedShaderDir;
    bool oidnInitTried = false;
    bool oidnAuxDirty = true;
    uint32_t nextCpuOidnTarget = 16u;

    // Detected DXR GPU info (model name, vendor/device ID, RTX series, FG HW cap)
    RtxGpuInfo gpuInfo;

    // NVIDIA DLSS 4.5+ Super Resolution (K/L/M), Ray Reconstruction (RR2), & Frame Generation (DLSS-G)
    DlssBackend dlss;
    FsrBackend fsr;
    XessUpscaler xess;
    TemporalTargets altTargets;
    TemporalTargets fsrFgTargets;
    std::atomic<uint32_t> selectedProvider{0};
    uint64_t lastUpscaleView = 0;
    uint32_t altQuality = 0, altDisplayW = 0, altDisplayH = 0;
    uint32_t altRenderW = 0, altRenderH = 0;
    std::atomic<int> temporalStatus{0};
    mutable std::mutex temporalInfoMutex;
    std::string temporalInfo;
    void setTemporalInfo(const std::string& text) {
        std::lock_guard<std::mutex> lock(temporalInfoMutex);
        temporalInfo = text;
    }

    std::wstring pluginDirectory;

    DlssFgBackend dlssFg;
    float prevFrameViewProj[16] = {};
    bool hasPrevFrame = false;
    bool dlssResetPending = true;
    bool prevUsedOidn = false;
    bool prevUsedRr = false;
    bool prevTemporalRr = false;
    uint32_t dlssFrameIndex = 0;
    uint32_t temporalFrameCounter = 0;
    uint32_t activeTemporalSeed = 0;
    std::chrono::steady_clock::time_point lastRenderTimeTp{};
    bool lastRtxMvecValid = false;
    float lastRtxMvecVp[16] = {};
    float compDepthJitterX = 0.0f;
    float compDepthJitterY = 0.0f;

    // Accumulation state
    uint32_t sampleIdx = 0;
    float lastViewProj[16] = {};
    float lastSkyTint[3] = {};
    float lastSkyInt = -1.0f;
    float lastSkyRot[16] = {};
    uint32_t lastOnlyArnold = 999u;
    bool lastFastOrbit = false;
    bool lastInInteraction = false;
    std::vector<RtxLight> lastLights;
    uint32_t lastVolFogMode = 0u;
    float lastVolFogSig[15] = {};
    uint64_t lastToonLightHash = 0ull;
    bool lastDofActive = false;
    float lastDofSig[6] = {};

    D3D12_CPU_DESCRIPTOR_HANDLE cpuHandle(uint32_t idx) const {
        D3D12_CPU_DESCRIPTOR_HANDLE h = descHeap->GetCPUDescriptorHandleForHeapStart();
        h.ptr += static_cast<SIZE_T>(idx) * descSize;
        return h;
    }

    D3D12_GPU_DESCRIPTOR_HANDLE gpuHandle(uint32_t idx) const {
        D3D12_GPU_DESCRIPTOR_HANDLE h = descHeap->GetGPUDescriptorHandleForHeapStart();
        h.ptr += static_cast<UINT64>(idx) * descSize;
        return h;
    }

    // 2-Slot Zero-Copy DX12 <-> OpenGL Shared Interop Cache (zero realloc on 50% <-> 100% orbit toggle!)
    struct SharedTexSlot {
        ComPtr<ID3D12Resource> tex;
        HANDLE ntHandle = nullptr;
        uint64_t allocBytes = 0;
        uint32_t w = 0;
        uint32_t h = 0;
        DXGI_FORMAT fmt = DXGI_FORMAT_UNKNOWN;
        uint64_t generation = 0;
        std::atomic<uint64_t> lastGlReadFenceVal{0};

        void reset() {
            if (ntHandle) {
                CloseHandle(ntHandle);
                ntHandle = nullptr;
            }
            tex.Reset();
            allocBytes = 0;
            w = 0;
            h = 0;
            fmt = DXGI_FORMAT_UNKNOWN;
            generation = 0;
            lastGlReadFenceVal.store(0ull, std::memory_order_release);
        }
        RtxSharedTexExport toExport() const {
            RtxSharedTexExport ex;
            ex.ntHandle = ntHandle;
            ex.allocBytes = allocBytes;
            ex.width = w;
            ex.height = h;
            ex.generation = generation;
            return ex;
        }
    };
    SharedTexSlot interopColorSlots[2];
    SharedTexSlot interopDepthSlots[2];
    SharedTexSlot interopVolSlots[2];
    SharedTexSlot interopFgExtColor;
    SharedTexSlot interopFgExtDepth;
    SharedTexSlot interopFgGenOut[kRtxFgMaxGenFrames];
    int interopColorNext = 0;
    int interopDepthNext = 0;
    int interopVolNext = 0;
    uint64_t interopTexGenCounter = 0;

    // Two strictly unidirectional shared fences prevent out-of-order timeline
    // signals and cross-API GPU deadlocks when DX12 async worker and OpenGL overlap:
    //   interopFence (DX12 -> GL): signaled ONLY by DX12, waited on ONLY by OpenGL.
    //   glToDxFence  (GL -> DX12): signaled ONLY by OpenGL, waited on ONLY by DX12.
    ComPtr<ID3D12Fence> interopFence;
    HANDLE interopFenceHandle = nullptr;
    HANDLE interopFenceEvent = nullptr;
    uint64_t interopFenceGen = 0;
    std::atomic<uint64_t> interopFenceVal{0};

    ComPtr<ID3D12Fence> glToDxFence;
    HANDLE glToDxFenceHandle = nullptr;
    HANDLE glToDxFenceEvent = nullptr;
    uint64_t glToDxFenceGen = 0;
    std::atomic<uint64_t> glToDxFenceVal{0};
    std::atomic<uint64_t> pendingGlInteropFenceVal{0};
    bool interopFailed = false;
    bool fgInteropFailed = false;
    bool dx12InFlight = false;
    // A playback submission already has a completion point. Reuse it only
    // before staging writes. General queue drains still signal a fresh value.
    uint64_t playbackComplete = 0;
    void waitPlaybackUpload() {
        if (!dx12InFlight) return;
        if (!playbackComplete || !fence || !fenceEvent) { waitGpu(); return; }
        if (fence->GetCompletedValue() < playbackComplete) {
            if (FAILED(fence->SetEventOnCompletion(playbackComplete,fenceEvent)) ||
                WaitForSingleObject(fenceEvent,INFINITE)!=WAIT_OBJECT_0) {
                waitGpu();
                return;
            }
        }
        playbackComplete = 0;
        dx12InFlight = false;
    }

    void waitGpu() {
        if (!queue || !fence || !fenceEvent) return;
        const uint64_t target = ++fenceVal;
        queue->Signal(fence.Get(), target);
        if (fence->GetCompletedValue() < target) {
            fence->SetEventOnCompletion(target, fenceEvent);
            WaitForSingleObject(fenceEvent, INFINITE);
        }
        dx12InFlight = false;
        playbackComplete = 0;
        fgInFlightFenceVal = 0;
    }

    void waitFgCmdDone() {
        if (!fence || !fenceEvent || fgInFlightFenceVal == 0) return;
        if (fence->GetCompletedValue() < fgInFlightFenceVal) {
            fence->SetEventOnCompletion(fgInFlightFenceVal, fenceEvent);
            WaitForSingleObject(fenceEvent, INFINITE);
        }
        fgInFlightFenceVal = 0;
    }

    void waitInteropGlDone() {
        const uint64_t target = pendingGlInteropFenceVal.load(std::memory_order_acquire);
        if (!glToDxFence || !glToDxFenceEvent || target == 0) return;
        if (glToDxFence->GetCompletedValue() < target) {
            glToDxFence->SetEventOnCompletion(target, glToDxFenceEvent);
            WaitForSingleObject(glToDxFenceEvent, 1500);
        }
    }

    bool ensureInteropFence() {
        if (interopFailed || !device) return false;
        if (interopFence && interopFenceHandle && interopFenceEvent &&
            glToDxFence && glToDxFenceHandle && glToDxFenceEvent) return true;
        ComPtr<ID3D12Fence> fDx, fGl;
        if (FAILED(device->CreateFence(0, D3D12_FENCE_FLAG_SHARED, IID_PPV_ARGS(&fDx))) ||
            FAILED(device->CreateFence(0, D3D12_FENCE_FLAG_SHARED, IID_PPV_ARGS(&fGl)))) {
            interopFailed = true;
            return false;
        }
        HANDLE hDx = nullptr, hGl = nullptr;
        if (FAILED(device->CreateSharedHandle(fDx.Get(), nullptr, GENERIC_ALL, nullptr, &hDx)) || !hDx ||
            FAILED(device->CreateSharedHandle(fGl.Get(), nullptr, GENERIC_ALL, nullptr, &hGl)) || !hGl) {
            if (hDx) CloseHandle(hDx);
            if (hGl) CloseHandle(hGl);
            interopFailed = true;
            return false;
        }
        HANDLE evDx = CreateEventW(nullptr, FALSE, FALSE, nullptr);
        HANDLE evGl = CreateEventW(nullptr, FALSE, FALSE, nullptr);
        if (!evDx || !evGl) {
            if (evDx) CloseHandle(evDx);
            if (evGl) CloseHandle(evGl);
            CloseHandle(hDx);
            CloseHandle(hGl);
            interopFailed = true;
            return false;
        }
        interopFence = fDx;
        interopFenceHandle = hDx;
        interopFenceEvent = evDx;
        interopFenceGen = ++interopTexGenCounter;
        interopFenceVal.store(0, std::memory_order_release);

        glToDxFence = fGl;
        glToDxFenceHandle = hGl;
        glToDxFenceEvent = evGl;
        glToDxFenceGen = ++interopTexGenCounter;
        glToDxFenceVal.store(0, std::memory_order_release);
        pendingGlInteropFenceVal.store(0, std::memory_order_release);
        return true;
    }

    SharedTexSlot* ensureSharedTex(SharedTexSlot slots[2], int& nextSlot, uint32_t w, uint32_t h, DXGI_FORMAT fmt, bool pingPong = false, uint64_t holdGen = 0ull) {
        if (interopFailed || !device || w == 0 || h == 0) return nullptr;
        int allocIdx = nextSlot;
        if (pingPong) {
            if (holdGen != 0ull && slots[allocIdx].generation == holdGen) {
                allocIdx ^= 1;
            }
            nextSlot = allocIdx ^ 1;
            if (slots[allocIdx].tex && slots[allocIdx].ntHandle &&
                slots[allocIdx].w == w && slots[allocIdx].h == h && slots[allocIdx].fmt == fmt) {
                return &slots[allocIdx];
            }
        } else {
            for (int i = 0; i < 2; ++i) {
                if (slots[i].tex && slots[i].ntHandle && slots[i].w == w && slots[i].h == h && slots[i].fmt == fmt) {
                    nextSlot = i ^ 1; // Ensure any subsequent async ping-pong writes to the OTHER slot!
                    return &slots[i];
                }
            }
            if (holdGen != 0ull && slots[allocIdx].generation == holdGen) {
                allocIdx ^= 1;
            }
        }
        waitGpu();
        waitInteropGlDone();
        SharedTexSlot& dst = slots[allocIdx];
        dst.reset();

        D3D12_RESOURCE_DESC d = {};
        d.Dimension = D3D12_RESOURCE_DIMENSION_TEXTURE2D;
        d.Width = w;
        d.Height = h;
        d.DepthOrArraySize = 1;
        d.MipLevels = 1;
        d.Format = fmt;
        d.SampleDesc.Count = 1;
        d.SampleDesc.Quality = 0;
        d.Layout = D3D12_TEXTURE_LAYOUT_UNKNOWN;
        d.Flags = D3D12_RESOURCE_FLAG_ALLOW_SIMULTANEOUS_ACCESS;

        auto hp = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
        ComPtr<ID3D12Resource> res;
        if (FAILED(device->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_SHARED, &d, D3D12_RESOURCE_STATE_COMMON, nullptr, IID_PPV_ARGS(&res)))) {
            interopFailed = true;
            return nullptr;
        }
        HANDLE ntH = nullptr;
        if (FAILED(device->CreateSharedHandle(res.Get(), nullptr, GENERIC_ALL, nullptr, &ntH)) || !ntH) {
            interopFailed = true;
            return nullptr;
        }
        D3D12_RESOURCE_ALLOCATION_INFO ai = device->GetResourceAllocationInfo(0, 1, &d);
        dst.tex = res;
        dst.ntHandle = ntH;
        dst.allocBytes = ai.SizeInBytes;
        dst.w = w;
        dst.h = h;
        dst.fmt = fmt;
        dst.generation = ++interopTexGenCounter;
        if (!pingPong) nextSlot = allocIdx ^ 1;
        return &dst;
    }

    SharedTexSlot* ensureSharedTexSingle(SharedTexSlot& dst, uint32_t w, uint32_t h, DXGI_FORMAT fmt, D3D12_RESOURCE_FLAGS extraFlags, bool& outFailFlag) {
        if (interopFailed || outFailFlag || !device || w == 0 || h == 0) return nullptr;
        if (dst.tex && dst.ntHandle && dst.w == w && dst.h == h && dst.fmt == fmt) {
            return &dst;
        }
        waitGpu();
        waitInteropGlDone();
        dst.reset();

        D3D12_RESOURCE_DESC d = {};
        d.Dimension = D3D12_RESOURCE_DIMENSION_TEXTURE2D;
        d.Width = w;
        d.Height = h;
        d.DepthOrArraySize = 1;
        d.MipLevels = 1;
        d.Format = fmt;
        d.SampleDesc.Count = 1;
        d.SampleDesc.Quality = 0;
        d.Layout = D3D12_TEXTURE_LAYOUT_UNKNOWN;
        d.Flags = D3D12_RESOURCE_FLAG_ALLOW_SIMULTANEOUS_ACCESS | extraFlags;

        auto hp = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
        ComPtr<ID3D12Resource> res;
        if (FAILED(device->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_SHARED, &d, D3D12_RESOURCE_STATE_COMMON, nullptr, IID_PPV_ARGS(&res)))) {
            outFailFlag = true;
            return nullptr;
        }
        HANDLE ntH = nullptr;
        if (FAILED(device->CreateSharedHandle(res.Get(), nullptr, GENERIC_ALL, nullptr, &ntH)) || !ntH) {
            outFailFlag = true;
            return nullptr;
        }
        D3D12_RESOURCE_ALLOCATION_INFO ai = device->GetResourceAllocationInfo(0, 1, &d);
        dst.tex = res;
        dst.ntHandle = ntH;
        dst.allocBytes = ai.SizeInBytes;
        dst.w = w;
        dst.h = h;
        dst.fmt = fmt;
        dst.generation = ++interopTexGenCounter;
        return &dst;
    }

    void releaseInteropResources() {
        waitGpu();
        waitInteropGlDone();
        for (int i = 0; i < 2; ++i) {
            interopColorSlots[i].reset();
            interopDepthSlots[i].reset();
            interopVolSlots[i].reset();
        }
        interopFgExtColor.reset();
        interopFgExtDepth.reset();
        for (uint32_t i = 0; i < kRtxFgMaxGenFrames; ++i) {
            interopFgGenOut[i].reset();
        }
        if (interopFenceHandle) { CloseHandle(interopFenceHandle); interopFenceHandle = nullptr; }
        if (interopFenceEvent) { CloseHandle(interopFenceEvent); interopFenceEvent = nullptr; }
        interopFence.Reset();
        interopFenceGen = 0;
        interopFenceVal.store(0, std::memory_order_release);
        if (glToDxFenceHandle) { CloseHandle(glToDxFenceHandle); glToDxFenceHandle = nullptr; }
        if (glToDxFenceEvent) { CloseHandle(glToDxFenceEvent); glToDxFenceEvent = nullptr; }
        glToDxFence.Reset();
        glToDxFenceGen = 0;
        glToDxFenceVal.store(0, std::memory_order_release);
        pendingGlInteropFenceVal.store(0, std::memory_order_release);
    }

    bool createUploadBuffer(const void* data, size_t bytes, ComPtr<ID3D12Resource>& outBuf) {
        auto hp = makeHeapProps(D3D12_HEAP_TYPE_UPLOAD);
        auto rd = makeBufferDesc(bytes);
        if (FAILED(device->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_NONE, &rd, D3D12_RESOURCE_STATE_GENERIC_READ, nullptr, IID_PPV_ARGS(&outBuf)))) {
            return false;
        }
        if (data && bytes > 0) {
            void* mapped = nullptr;
            D3D12_RANGE range = { 0, 0 };
            if (FAILED(outBuf->Map(0, &range, &mapped))) return false;
            std::memcpy(mapped, data, bytes);
            outBuf->Unmap(0, nullptr);
        }
        return true;
    }

    bool createDefaultBufferFromData(const void* data, size_t bytes, ComPtr<ID3D12Resource>& outBuf, ComPtr<ID3D12Resource>& stagingKeep, size_t allocBytes = 0) {
        size_t bufBytes = std::max(bytes, allocBytes);
        auto hpDef = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
        auto rd = makeBufferDesc(bufBytes);
        if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rd, D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&outBuf)))) {
            return false;
        }
        if (!createUploadBuffer(data, bytes, stagingKeep)) return false;
        cmdList->CopyBufferRegion(outBuf.Get(), 0, stagingKeep.Get(), 0, bytes);
        auto bar = makeTransition(outBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        cmdList->ResourceBarrier(1, &bar);
        return true;
    }

    bool createTexture2DFromData(int w, int h, bool isFloat, const void* srcData, ComPtr<ID3D12Resource>& outTex, ComPtr<ID3D12Resource>& stagingKeep, bool useHalfFloat = false) {
        DXGI_FORMAT fmt = isFloat ? (useHalfFloat ? DXGI_FORMAT_R16G16B16A16_FLOAT : DXGI_FORMAT_R32G32B32A32_FLOAT) : DXGI_FORMAT_R8G8B8A8_UNORM;
        uint32_t bpp = isFloat ? (useHalfFloat ? 8u : 16u) : 4u;
        D3D12_RESOURCE_DESC td = {};
        td.Dimension = D3D12_RESOURCE_DIMENSION_TEXTURE2D;
        td.Width = static_cast<UINT64>(std::max(w, 1));
        td.Height = static_cast<UINT>(std::max(h, 1));
        td.DepthOrArraySize = 1;
        td.MipLevels = 1;
        td.Format = fmt;
        td.SampleDesc.Count = 1;
        td.Layout = D3D12_TEXTURE_LAYOUT_UNKNOWN;
        auto hpDef = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
        if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &td, D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&outTex)))) {
            return false;
        }

        uint32_t srcPitch = static_cast<uint32_t>(w) * bpp;
        uint32_t dstPitch = static_cast<uint32_t>(alignUp(srcPitch, D3D12_TEXTURE_DATA_PITCH_ALIGNMENT));
        size_t totalBytes = static_cast<size_t>(dstPitch) * static_cast<size_t>(h);
        if (!createUploadBuffer(nullptr, totalBytes, stagingKeep)) return false;
        uint8_t* mapped = nullptr;
        D3D12_RANGE range = { 0, 0 };
        if (FAILED(stagingKeep->Map(0, &range, reinterpret_cast<void**>(&mapped)))) return false;
        if (isFloat && useHalfFloat) {
            const float* srcF = reinterpret_cast<const float*>(srcData);
            const size_t count = static_cast<size_t>(w) * 4u;
            for (int y = 0; y < h; ++y) {
                uint16_t* dstRow = reinterpret_cast<uint16_t*>(mapped + static_cast<size_t>(y) * dstPitch);
                const float* srcRow = srcF + static_cast<size_t>(y) * count;
                convertFloatRowToHalfRtx(srcRow, dstRow, count);
            }
        } else {
            const uint8_t* srcBytes = reinterpret_cast<const uint8_t*>(srcData);
            for (int y = 0; y < h; ++y) {
                std::memcpy(mapped + static_cast<size_t>(y) * dstPitch, srcBytes + static_cast<size_t>(y) * srcPitch, srcPitch);
            }
        }
        stagingKeep->Unmap(0, nullptr);

        D3D12_TEXTURE_COPY_LOCATION dstLoc = {};
        dstLoc.pResource = outTex.Get();
        dstLoc.Type = D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX;
        dstLoc.SubresourceIndex = 0;

        D3D12_TEXTURE_COPY_LOCATION srcLoc = {};
        srcLoc.pResource = stagingKeep.Get();
        srcLoc.Type = D3D12_TEXTURE_COPY_TYPE_PLACED_FOOTPRINT;
        srcLoc.PlacedFootprint.Offset = 0;
        srcLoc.PlacedFootprint.Footprint.Format = fmt;
        srcLoc.PlacedFootprint.Footprint.Width = static_cast<UINT>(w);
        srcLoc.PlacedFootprint.Footprint.Height = static_cast<UINT>(h);
        srcLoc.PlacedFootprint.Footprint.Depth = 1;
        srcLoc.PlacedFootprint.Footprint.RowPitch = dstPitch;

        cmdList->CopyTextureRegion(&dstLoc, 0, 0, 0, &srcLoc, nullptr);
        auto bar = makeTransition(outTex.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        cmdList->ResourceBarrier(1, &bar);
        return true;
    }

    void writeBufferSrv(uint32_t slot, ID3D12Resource* res, uint32_t count, uint32_t stride, uint64_t first = 0) {
        D3D12_SHADER_RESOURCE_VIEW_DESC d = {};
        d.Format = DXGI_FORMAT_UNKNOWN;
        d.ViewDimension = D3D12_SRV_DIMENSION_BUFFER;
        d.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        d.Buffer.FirstElement = first;
        d.Buffer.NumElements = std::max(count, 1u);
        d.Buffer.StructureByteStride = stride;
        device->CreateShaderResourceView(res, &d, cpuHandle(slot));
    }

    bool allocateHighVertices(uint64_t capacity, ComPtr<ID3D12Resource>& high, HRESULT& hr) {
        high.Reset();
        if (capacity <= kHighStart) return true;
        auto hp = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
        auto desc = makeBufferDesc(std::max<uint64_t>((capacity - kHighStart) * sizeof(RtxVertex), 256u));
        hr = device->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_NONE, &desc,
            D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, nullptr, IID_PPV_ARGS(&high));
        return SUCCEEDED(hr);
    }

    static void copyVertexRange(ID3D12GraphicsCommandList* list,
                                ID3D12Resource* base, ID3D12Resource* high,
                                uint64_t dst, ID3D12Resource* src, uint64_t srcOffset, uint64_t bytes) {
        constexpr uint64_t boundary = uint64_t(kHighStart) * sizeof(RtxVertex);
        const uint64_t skip = dst < boundary ? std::min(bytes, boundary - dst) : 0;
        if (skip) list->CopyBufferRegion(base, dst, src, srcOffset, skip);
        if (skip == bytes) return;
        auto before = makeTransition(high, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST);
        list->ResourceBarrier(1, &before);
        list->CopyBufferRegion(high, dst + skip - boundary, src, srcOffset + skip, bytes - skip);
        auto after = makeTransition(high, D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        list->ResourceBarrier(1, &after);
    }

    void writeVertexPages() {
        // Keep t1 populated for the fixed scene table. Empty pages alias one valid
        // vertex, so shrinking or replacing a scene cannot leave stale descriptors.
        writeBufferSrv(kDescVertices, vbBuf.Get(), std::min(vbCapVerts, kVertexPageSize), sizeof(RtxVertex));
        for (uint32_t p = 0; p < kVertexPageCount; ++p) {
            const uint32_t start = p * kVertexPageSize;
            const uint32_t n = start < vbCapVerts ? std::min(kVertexPageSize, vbCapVerts - start) : 0u;
            const bool high = n && start >= kHighStart;
            const uint32_t local = high ? start - kHighStart : start;
            writeBufferSrv(kDescVertexPages + p, high ? vbHigh.Get() : vbBuf.Get(), n, sizeof(RtxVertex), n ? local : 0u);
        }
    }

    void writeTexture2DSrv(uint32_t slot, ID3D12Resource* res, DXGI_FORMAT fmt) {
        D3D12_SHADER_RESOURCE_VIEW_DESC d = {};
        d.Format = fmt;
        d.ViewDimension = D3D12_SRV_DIMENSION_TEXTURE2D;
        d.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        d.Texture2D.MipLevels = 1;
        device->CreateShaderResourceView(res, &d, cpuHandle(slot));
    }

    void writeTexture2DUav(uint32_t slot, ID3D12Resource* res, DXGI_FORMAT fmt) {
        D3D12_UNORDERED_ACCESS_VIEW_DESC d = {};
        d.Format = fmt;
        d.ViewDimension = D3D12_UAV_DIMENSION_TEXTURE2D;
        device->CreateUnorderedAccessView(res, nullptr, &d, cpuHandle(slot));
    }

    void bindRtDescriptors(const RtSlot& rt) {
        writeTexture2DUav(kDescUavAccum, rt.accumTex.Get(), DXGI_FORMAT_R32G32B32A32_FLOAT);
        writeTexture2DUav(kDescUavAlbedo, rt.albedoTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DUav(kDescUavNormDepth, rt.normDepthTex.Get(), DXGI_FORMAT_R32G32B32A32_FLOAT);
        writeTexture2DUav(kDescUavNdcDepth, rt.ndcDepthTex.Get(), DXGI_FORMAT_R32_FLOAT);
        writeTexture2DUav(kDescUavAccumSpec, rt.accumSpecTex.Get(), DXGI_FORMAT_R32G32B32A32_FLOAT);
        writeTexture2DUav(kDescUavMotionVec, rt.motionVecTex.Get(), DXGI_FORMAT_R16G16_FLOAT);
        writeTexture2DUav(kDescUavRrDiffAlbedo, rt.rrDiffAlbedoTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DUav(kDescUavRrSpecAlbedo, rt.rrSpecAlbedoTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DUav(kDescUavRrNormRough, rt.rrNormRoughTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DUav(kDescUavRrSpecHitDist, rt.rrSpecHitDistTex.Get(), DXGI_FORMAT_R16_FLOAT);
        writeTexture2DUav(kDescUavAccumVolFog, rt.accumVolTex.Get(), DXGI_FORMAT_R32G32B32A32_FLOAT);
        writeTexture2DUav(kDescUavCompDepth, rt.compDepthTex.Get(), DXGI_FORMAT_R32_FLOAT);
        writeTexture2DSrv(kDescSrvAccum, rt.accumTex.Get(), DXGI_FORMAT_R32G32B32A32_FLOAT);
        writeTexture2DSrv(kDescSrvAlbedo, rt.albedoTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DSrv(kDescSrvNormDepth, rt.normDepthTex.Get(), DXGI_FORMAT_R32G32B32A32_FLOAT);
        writeTexture2DSrv(kDescSrvAccumSpec, rt.accumSpecTex.Get(), DXGI_FORMAT_R32G32B32A32_FLOAT);
        writeTexture2DSrv(kDescSrvPing, rt.pingTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DUav(kDescUavPing, rt.pingTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DSrv(kDescSrvPong, rt.pongTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DUav(kDescUavPong, rt.pongTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DSrv(kDescSrvSpecPing, rt.specPingTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DUav(kDescUavSpecPing, rt.specPingTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DSrv(kDescSrvSpecPong, rt.specPongTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DUav(kDescUavSpecPong, rt.specPongTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DSrv(kDescSrvAccumVolFog, rt.accumVolTex.Get(), DXGI_FORMAT_R32G32B32A32_FLOAT);
        writeTexture2DSrv(kDescSrvVolPing, rt.volPingTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DUav(kDescUavVolPing, rt.volPingTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DSrv(kDescSrvVolPong, rt.volPongTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DUav(kDescUavVolPong, rt.volPongTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DSrv(kDescSrvMotionVec, rt.motionVecTex.Get(), DXGI_FORMAT_R16G16_FLOAT);
        writeTexture2DSrv(kDescSrvVolHistory, rt.volHistoryTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DSrv(kDescSrvPrevNormDepth, rt.prevNormDepthTex.Get(), DXGI_FORMAT_R32G32B32A32_FLOAT);
        writeTexture2DSrv(kDescSrvOslBaseLit, rt.oslBaseLitTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DSrv(kDescSrvOslNormRough, rt.oslNormRoughTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DSrv(kDescSrvOslEmitMetal, rt.oslEmitMetalTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DUav(kDescOslUavBaseLit, rt.oslBaseLitTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DUav(kDescOslUavNormRough, rt.oslNormRoughTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
        writeTexture2DUav(kDescOslUavEmitMetal, rt.oslEmitMetalTex.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT);
    }

    bool ensureRenderTargets(uint32_t w, uint32_t h) {
        if (activeRtSlot >= 0 && rtSlots[activeRtSlot].w == w && rtSlots[activeRtSlot].h == h && rtSlots[activeRtSlot].accumTex) {
            return true;
        }
        // Check if the other cached slot already matches (e.g. instant 50% <-> 100% dynamic-res switch, ZERO GPU allocs!)
        for (int s = 0; s < 2; ++s) {
            if (rtSlots[s].w == w && rtSlots[s].h == h && rtSlots[s].accumTex) {
                activeRtSlot = s;
                bindRtDescriptors(rtSlots[s]);
                hostColorRgba16f.resize(static_cast<size_t>(w) * h * 4u);
                hostDepth32f.resize(static_cast<size_t>(w) * h);
                hostAlbedoRgba16f.resize(static_cast<size_t>(w) * h * 4u);
                hostNormDepthRgba32f.resize(static_cast<size_t>(w) * h * 4u);
                hostVolFogRgba16f.resize(static_cast<size_t>(w) * h * 4u);
                sampleIdx = 0;
                oidnAuxDirty = true;
                nextCpuOidnTarget = 16u;
                dlssResetPending = true;
                return true;
            }
        }

        waitGpu();
        int targetSlot = (activeRtSlot == 0) ? 1 : 0;
        RtSlot& rt = rtSlots[targetSlot];
        rt.reset();

        auto makeRt = [&](DXGI_FORMAT fmt, ComPtr<ID3D12Resource>& out) -> bool {
            D3D12_RESOURCE_DESC d = {};
            d.Dimension = D3D12_RESOURCE_DIMENSION_TEXTURE2D;
            d.Width = w;
            d.Height = h;
            d.DepthOrArraySize = 1;
            d.MipLevels = 1;
            d.Format = fmt;
            d.SampleDesc.Count = 1;
            d.Flags = D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS;
            auto hp = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
            return SUCCEEDED(device->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_NONE, &d, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, nullptr, IID_PPV_ARGS(&out)));
        };

        if (!makeRt(DXGI_FORMAT_R32G32B32A32_FLOAT, rt.accumTex)) return false;
        if (!makeRt(DXGI_FORMAT_R32G32B32A32_FLOAT, rt.accumSpecTex)) return false;
        if (!makeRt(DXGI_FORMAT_R16G16B16A16_FLOAT, rt.albedoTex)) return false;
        if (!makeRt(DXGI_FORMAT_R32G32B32A32_FLOAT, rt.normDepthTex)) return false;
        if (!makeRt(DXGI_FORMAT_R32_FLOAT, rt.ndcDepthTex)) return false;
        if (!makeRt(DXGI_FORMAT_R32_FLOAT, rt.compDepthTex)) return false;
        if (!makeRt(DXGI_FORMAT_R16G16_FLOAT, rt.motionVecTex)) return false;
        if (!makeRt(DXGI_FORMAT_R16G16B16A16_FLOAT, rt.rrDiffAlbedoTex)) return false;
        if (!makeRt(DXGI_FORMAT_R16G16B16A16_FLOAT, rt.rrSpecAlbedoTex)) return false;
        if (!makeRt(DXGI_FORMAT_R16G16B16A16_FLOAT, rt.rrNormRoughTex)) return false;
        if (!makeRt(DXGI_FORMAT_R16_FLOAT, rt.rrSpecHitDistTex)) return false;
        if (!makeRt(DXGI_FORMAT_R16G16B16A16_FLOAT, rt.pingTex)) return false;
        if (!makeRt(DXGI_FORMAT_R16G16B16A16_FLOAT, rt.pongTex)) return false;
        if (!makeRt(DXGI_FORMAT_R16G16B16A16_FLOAT, rt.specPingTex)) return false;
        if (!makeRt(DXGI_FORMAT_R16G16B16A16_FLOAT, rt.specPongTex)) return false;
        if (!makeRt(DXGI_FORMAT_R32G32B32A32_FLOAT, rt.accumVolTex)) return false;
        if (!makeRt(DXGI_FORMAT_R16G16B16A16_FLOAT, rt.volPingTex)) return false;
        if (!makeRt(DXGI_FORMAT_R16G16B16A16_FLOAT, rt.volPongTex)) return false;
        if (!makeRt(DXGI_FORMAT_R16G16B16A16_FLOAT, rt.oslBaseLitTex)) return false;
        if (!makeRt(DXGI_FORMAT_R16G16B16A16_FLOAT, rt.oslNormRoughTex)) return false;
        if (!makeRt(DXGI_FORMAT_R16G16B16A16_FLOAT, rt.oslEmitMetalTex)) return false;
        auto makeHistoryTex = [&](DXGI_FORMAT fmt, ComPtr<ID3D12Resource>& out) -> bool {
            D3D12_RESOURCE_DESC d = {};
            d.Dimension = D3D12_RESOURCE_DIMENSION_TEXTURE2D;
            d.Width = w;
            d.Height = h;
            d.DepthOrArraySize = 1;
            d.MipLevels = 1;
            d.Format = fmt;
            d.SampleDesc.Count = 1;
            d.Flags = D3D12_RESOURCE_FLAG_NONE;
            auto hp = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
            return SUCCEEDED(device->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_NONE, &d, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, nullptr, IID_PPV_ARGS(&out)));
        };
        if (!makeHistoryTex(DXGI_FORMAT_R16G16B16A16_FLOAT, rt.volHistoryTex)) return false;
        if (!makeHistoryTex(DXGI_FORMAT_R32G32B32A32_FLOAT, rt.prevNormDepthTex)) return false;
        rt.hasVolHistory = false;

        rt.colorRowPitch = static_cast<uint32_t>(alignUp(static_cast<uint64_t>(w) * 8u, D3D12_TEXTURE_DATA_PITCH_ALIGNMENT));
        rt.depthRowPitch = static_cast<uint32_t>(alignUp(static_cast<uint64_t>(w) * 4u, D3D12_TEXTURE_DATA_PITCH_ALIGNMENT));
        rt.normDepthRowPitch = static_cast<uint32_t>(alignUp(static_cast<uint64_t>(w) * 16u, D3D12_TEXTURE_DATA_PITCH_ALIGNMENT));
        auto hpRb = makeHeapProps(D3D12_HEAP_TYPE_READBACK);
        auto rdCol = makeBufferDesc(static_cast<uint64_t>(rt.colorRowPitch) * h);
        auto rdDep = makeBufferDesc(static_cast<uint64_t>(rt.depthRowPitch) * h);
        auto rdNd  = makeBufferDesc(static_cast<uint64_t>(rt.normDepthRowPitch) * h);
        if (FAILED(device->CreateCommittedResource(&hpRb, D3D12_HEAP_FLAG_NONE, &rdCol, D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&rt.colorReadback)))) return false;
        if (FAILED(device->CreateCommittedResource(&hpRb, D3D12_HEAP_FLAG_NONE, &rdDep, D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&rt.depthReadback)))) return false;
        if (FAILED(device->CreateCommittedResource(&hpRb, D3D12_HEAP_FLAG_NONE, &rdCol, D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&rt.albedoReadback)))) return false;
        if (FAILED(device->CreateCommittedResource(&hpRb, D3D12_HEAP_FLAG_NONE, &rdNd,  D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&rt.normDepthReadback)))) return false;
        if (FAILED(device->CreateCommittedResource(&hpRb, D3D12_HEAP_FLAG_NONE, &rdCol, D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&rt.volReadback)))) return false;
        rt.colorReadback->Map(0, nullptr, reinterpret_cast<void**>(&rt.colorReadbackPtr));
        rt.depthReadback->Map(0, nullptr, reinterpret_cast<void**>(&rt.depthReadbackPtr));
        rt.volReadback->Map(0, nullptr, reinterpret_cast<void**>(&rt.volReadbackPtr));

        rt.w = w;
        rt.h = h;
        activeRtSlot = targetSlot;
        bindRtDescriptors(rt);

        hostColorRgba16f.resize(static_cast<size_t>(w) * h * 4u);
        hostDepth32f.resize(static_cast<size_t>(w) * h);
        hostAlbedoRgba16f.resize(static_cast<size_t>(w) * h * 4u);
        hostNormDepthRgba32f.resize(static_cast<size_t>(w) * h * 4u);
        hostVolFogRgba16f.resize(static_cast<size_t>(w) * h * 4u);
        sampleIdx = 0;
        oidnAuxDirty = true;
        nextCpuOidnTarget = 16u;
        dlssResetPending = true;
        return true;
    }

    bool init(const std::string& shaderDir) {
        if (available) return true;
        err.clear();

        hD3d12 = LoadLibraryA("d3d12.dll");
        hDxgi = LoadLibraryA("dxgi.dll");
        if (!hD3d12 || !hDxgi) {
            err = "DX12 runtime DLLs (d3d12.dll/dxgi.dll) not found";
            return false;
        }
        auto fnCreateFactory = reinterpret_cast<HRESULT(WINAPI*)(UINT, REFIID, void**)>(GetProcAddress(hDxgi, "CreateDXGIFactory2"));
        auto fnCreateDevice = reinterpret_cast<HRESULT(WINAPI*)(IUnknown*, D3D_FEATURE_LEVEL, REFIID, void**)>(GetProcAddress(hD3d12, "D3D12CreateDevice"));
        auto fnSerializeRS = reinterpret_cast<HRESULT(WINAPI*)(const D3D12_VERSIONED_ROOT_SIGNATURE_DESC*, ID3DBlob**, ID3DBlob**)>(GetProcAddress(hD3d12, "D3D12SerializeVersionedRootSignature"));
        if (!fnCreateFactory || !fnCreateDevice || !fnSerializeRS) {
            err = "DX12 entry points missing";
            return false;
        }

        ComPtr<IDXGIFactory6> factory;
        if (FAILED(fnCreateFactory(0, IID_PPV_ARGS(&factory)))) {
            err = "CreateDXGIFactory2 failed";
            return false;
        }

        // Find hardware adapter supporting DXR Tier 1.1 (prefer NVIDIA RTX 0x10DE when multiple GPUs exist so DLSS + CUDA OIDN work!)
        ComPtr<IDXGIAdapter1> chosen;
        ComPtr<ID3D12Device5> fallbackDev;
        ComPtr<IDXGIAdapter1> fallbackAdp;
        for (UINT idx = 0; ; ++idx) {
            ComPtr<IDXGIAdapter1> adp;
            if (FAILED(factory->EnumAdapterByGpuPreference(idx, DXGI_GPU_PREFERENCE_HIGH_PERFORMANCE, IID_PPV_ARGS(&adp)))) break;
            DXGI_ADAPTER_DESC1 ad = {};
            adp->GetDesc1(&ad);
            if (ad.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) continue;
            ComPtr<ID3D12Device5> dev;
            if (FAILED(fnCreateDevice(adp.Get(), D3D_FEATURE_LEVEL_12_1, IID_PPV_ARGS(&dev)))) continue;
            D3D12_FEATURE_DATA_D3D12_OPTIONS5 opt5 = {};
            if (SUCCEEDED(dev->CheckFeatureSupport(D3D12_FEATURE_D3D12_OPTIONS5, &opt5, sizeof(opt5))) &&
                opt5.RaytracingTier >= D3D12_RAYTRACING_TIER_1_1) {
                if (ad.VendorId == 0x10DEu) {
                    device = dev;
                    chosen = adp;
                    break;
                }
                if (!fallbackDev) {
                    fallbackDev = dev;
                    fallbackAdp = adp;
                }
            }
        }
        if (!device && fallbackDev) {
            device = fallbackDev;
            chosen = fallbackAdp;
        }
        if (!device) {
            err = "No DXR Tier 1.1 capable GPU found";
            return false;
        }
        if (chosen) {
            chosen.As(&budgetAdapter);
            DXGI_ADAPTER_DESC1 chosenDesc = {};
            if (SUCCEEDED(chosen->GetDesc1(&chosenDesc))) {
                gpuInfo = RtxEngine::classifyNvidiaGpu(
                    wideToUtf8(chosenDesc.Description),
                    chosenDesc.VendorId,
                    chosenDesc.DeviceId
                );
            }
        }

        D3D12_COMMAND_QUEUE_DESC qd = {};
        qd.Type = D3D12_COMMAND_LIST_TYPE_DIRECT;
        if (FAILED(device->CreateCommandQueue(&qd, IID_PPV_ARGS(&queue)))) { err = "CreateCommandQueue failed"; return false; }
        if (FAILED(device->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT, IID_PPV_ARGS(&cmdAlloc)))) { err = "CreateCommandAllocator failed"; return false; }
        if (FAILED(device->CreateCommandList(0, D3D12_COMMAND_LIST_TYPE_DIRECT, cmdAlloc.Get(), nullptr, IID_PPV_ARGS(&cmdList)))) { err = "CreateCommandList failed"; return false; }
        cmdList->Close();
        if (SUCCEEDED(device->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT, IID_PPV_ARGS(&fgCmdAlloc)))) {
            if (SUCCEEDED(device->CreateCommandList(0, D3D12_COMMAND_LIST_TYPE_DIRECT, fgCmdAlloc.Get(), nullptr, IID_PPV_ARGS(&fgCmdList)))) {
                fgCmdList->Close();
            } else {
                fgCmdAlloc.Reset();
            }
        }
        if (FAILED(device->CreateFence(0, D3D12_FENCE_FLAG_NONE, IID_PPV_ARGS(&fence)))) { err = "CreateFence failed"; return false; }
        fenceEvent = CreateEventA(nullptr, FALSE, FALSE, nullptr);

        D3D12_DESCRIPTOR_HEAP_DESC hd = {};
        hd.Type = D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV;
        hd.NumDescriptors = kDescHeapSize;
        hd.Flags = D3D12_DESCRIPTOR_HEAP_FLAG_SHADER_VISIBLE;
        if (FAILED(device->CreateDescriptorHeap(&hd, IID_PPV_ARGS(&descHeap)))) { err = "CreateDescriptorHeap failed"; return false; }
        descSize = device->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV);

        // Load precompiled DXIL shaders
        std::vector<uint8_t> ptDxil, dnDxil;
        std::string ptPath = shaderDir + "\\rtx_pathtracer.dxil";
        std::string dnPath = shaderDir + "\\rtx_denoise.dxil";
        if (!readBinaryFile(ptPath, ptDxil)) { err = "Missing shader: " + ptPath; return false; }
        if (!readBinaryFile(dnPath, dnDxil)) { err = "Missing shader: " + dnPath; return false; }

        // Path tracer Root Signature:
        //   param 0: CBV b0 (FrameCB)
        //   param 1: DescriptorTable SRV t0..t8 (9)
        //   param 2: DescriptorTable UAV u0..u3 (4)
        //   param 3: DescriptorTable SRV t0..t511 space1 (bindless textures)
        //   static sampler s0: linear wrap
        D3D12_DESCRIPTOR_RANGE1 rSrv = {};
        rSrv.RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_SRV;
        rSrv.NumDescriptors = 9;
        rSrv.BaseShaderRegister = 0;
        rSrv.RegisterSpace = 0;
        rSrv.Flags = D3D12_DESCRIPTOR_RANGE_FLAG_DATA_VOLATILE;
        rSrv.OffsetInDescriptorsFromTableStart = 0;

        D3D12_DESCRIPTOR_RANGE1 rUav = {};
        rUav.RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_UAV;
        rUav.NumDescriptors = 12; // u0..u11 (+accumVolFog, +compDepth)
        rUav.BaseShaderRegister = 0;
        rUav.RegisterSpace = 0;
        rUav.Flags = D3D12_DESCRIPTOR_RANGE_FLAG_DATA_VOLATILE;
        rUav.OffsetInDescriptorsFromTableStart = 0;

        D3D12_DESCRIPTOR_RANGE1 rBindless = {};
        rBindless.RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_SRV;
        rBindless.NumDescriptors = kMaxBindlessTextures;
        rBindless.BaseShaderRegister = 0;
        rBindless.RegisterSpace = 1;
        rBindless.Flags = D3D12_DESCRIPTOR_RANGE_FLAG_DESCRIPTORS_VOLATILE | D3D12_DESCRIPTOR_RANGE_FLAG_DATA_VOLATILE;
        rBindless.OffsetInDescriptorsFromTableStart = 0;

        D3D12_DESCRIPTOR_RANGE1 rLightLink[2] = {};
        rLightLink[0].RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_SRV;
        rLightLink[0].NumDescriptors = 13; // t9=gLightLinkMasks .. t18=gPrevInstanceWorld, t19..t21=gOsl*
        rLightLink[0].BaseShaderRegister = 9;
        rLightLink[0].RegisterSpace = 0;
        rLightLink[0].Flags = D3D12_DESCRIPTOR_RANGE_FLAG_DATA_VOLATILE;
        rLightLink[0].OffsetInDescriptorsFromTableStart = 0;
        rLightLink[1].RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_SRV;
        rLightLink[1].NumDescriptors = 8; // t27..t34 = gOslInstrs..gObjToWorld (unified opacity/graph VM!)
        rLightLink[1].BaseShaderRegister = 27;
        rLightLink[1].RegisterSpace = 0;
        rLightLink[1].Flags = D3D12_DESCRIPTOR_RANGE_FLAG_DATA_VOLATILE;
        rLightLink[1].OffsetInDescriptorsFromTableStart = kDescOslInstrs - kDescLightLinkMasks;

        D3D12_ROOT_PARAMETER1 ptParams[13] = {};
        ptParams[0].ParameterType = D3D12_ROOT_PARAMETER_TYPE_CBV;
        ptParams[0].Descriptor.ShaderRegister = 0;
        ptParams[0].Descriptor.RegisterSpace = 0;
        ptParams[0].ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;

        ptParams[1].ParameterType = D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
        D3D12_DESCRIPTOR_RANGE1 sceneRanges[2] = { rSrv, rSrv };
        sceneRanges[1].NumDescriptors = kVertexPageCount;
        sceneRanges[1].RegisterSpace = 3;
        sceneRanges[1].OffsetInDescriptorsFromTableStart = kDescVertexPages;
        ptParams[1].DescriptorTable.NumDescriptorRanges = 2;
        ptParams[1].DescriptorTable.pDescriptorRanges = sceneRanges;
        ptParams[1].ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;

        ptParams[2].ParameterType = D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
        ptParams[2].DescriptorTable.NumDescriptorRanges = 1;
        ptParams[2].DescriptorTable.pDescriptorRanges = &rUav;
        ptParams[2].ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;

        ptParams[3].ParameterType = D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
        ptParams[3].DescriptorTable.NumDescriptorRanges = 1;
        ptParams[3].DescriptorTable.pDescriptorRanges = &rBindless;
        ptParams[3].ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;

        ptParams[4].ParameterType = D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
        ptParams[4].DescriptorTable.NumDescriptorRanges = 2;
        ptParams[4].DescriptorTable.pDescriptorRanges = rLightLink;
        ptParams[4].ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;

        D3D12_STATIC_SAMPLER_DESC samps[2] = {};
        samps[0].Filter = D3D12_FILTER_MIN_MAG_MIP_LINEAR;
        samps[0].AddressU = D3D12_TEXTURE_ADDRESS_MODE_WRAP;
        samps[0].AddressV = D3D12_TEXTURE_ADDRESS_MODE_WRAP;
        samps[0].AddressW = D3D12_TEXTURE_ADDRESS_MODE_WRAP;
        samps[0].MaxLOD = D3D12_FLOAT32_MAX;
        samps[0].ShaderRegister = 0;
        samps[0].RegisterSpace = 0;
        samps[0].ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;

        samps[1].Filter = D3D12_FILTER_MIN_MAG_MIP_LINEAR;
        samps[1].AddressU = D3D12_TEXTURE_ADDRESS_MODE_CLAMP;
        samps[1].AddressV = D3D12_TEXTURE_ADDRESS_MODE_CLAMP;
        samps[1].AddressW = D3D12_TEXTURE_ADDRESS_MODE_CLAMP;
        samps[1].MaxLOD = D3D12_FLOAT32_MAX;
        samps[1].ShaderRegister = 1;
        samps[1].RegisterSpace = 0;
        samps[1].ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;

        D3D12_VERSIONED_ROOT_SIGNATURE_DESC ptRsDesc = {};
        ptRsDesc.Version = D3D_ROOT_SIGNATURE_VERSION_1_1;
        ptRsDesc.Desc_1_1.NumParameters = 5;
        ptRsDesc.Desc_1_1.pParameters = ptParams;
        ptRsDesc.Desc_1_1.NumStaticSamplers = 2;
        ptRsDesc.Desc_1_1.pStaticSamplers = samps;

        ComPtr<ID3DBlob> rsBlob, errBlob;
        if (FAILED(fnSerializeRS(&ptRsDesc, &rsBlob, &errBlob))) {
            err = errBlob ? std::string(static_cast<const char*>(errBlob->GetBufferPointer()), errBlob->GetBufferSize()) : "PT root sig serialize failed";
            return false;
        }
        if (FAILED(device->CreateRootSignature(0, rsBlob->GetBufferPointer(), rsBlob->GetBufferSize(), IID_PPV_ARGS(&ptRootSig)))) {
            err = "CreateRootSignature(PT) failed";
            return false;
        }

        // Create wavefront root signature & indirect buffers up front so all PSOs
        // (pathtracer + wavefront stages + denoise) can compile concurrently on CPU threads.
        {
            for(unsigned i=0;i<5;++i){
                ptParams[5+i].ParameterType=D3D12_ROOT_PARAMETER_TYPE_UAV;
                ptParams[5+i].Descriptor.ShaderRegister=12+i;
                ptParams[5+i].Descriptor.Flags=D3D12_ROOT_DESCRIPTOR_FLAG_DATA_VOLATILE;
            }
            ptParams[10].ParameterType=D3D12_ROOT_PARAMETER_TYPE_32BIT_CONSTANTS;
            ptParams[10].Constants={1,0,4};
            ptParams[11]=ptParams[5];
            ptParams[11].Descriptor.ShaderRegister=17;
            ptParams[12]=ptParams[5];
            ptParams[12].Descriptor.ShaderRegister=18;
            ptRsDesc.Desc_1_1.NumParameters=13;
            rsBlob.Reset();errBlob.Reset();
            wave.failed=FAILED(fnSerializeRS(&ptRsDesc,&rsBlob,&errBlob)) ||
                FAILED(device->CreateRootSignature(0,rsBlob->GetBufferPointer(),rsBlob->GetBufferSize(),
                    IID_PPV_ARGS(&wave.root)));
            D3D12_INDIRECT_ARGUMENT_DESC indirect{};
            indirect.Type=D3D12_INDIRECT_ARGUMENT_TYPE_DISPATCH;
            D3D12_COMMAND_SIGNATURE_DESC signature{};
            signature.ByteStride=sizeof(D3D12_DISPATCH_ARGUMENTS);
            signature.NumArgumentDescs=1;
            signature.pArgumentDescs=&indirect;
            auto heap=makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
            auto desc=makeBufferDesc(16,D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
            wave.failed=wave.failed || FAILED(device->CreateCommandSignature(&signature,nullptr,IID_PPV_ARGS(&wave.dispatch))) ||
                FAILED(device->CreateCommittedResource(&heap,D3D12_HEAP_FLAG_NONE,&desc,
                    D3D12_RESOURCE_STATE_UNORDERED_ACCESS,nullptr,IID_PPV_ARGS(&wave.args)));
            if(GetEnvironmentVariableW(L"REATOON_WAVE_TIMING",nullptr,0)){
                auto heapRead=makeHeapProps(D3D12_HEAP_TYPE_READBACK);
                auto descRead=makeBufferDesc(Wavefront::maxStamps*sizeof(UINT64));
                D3D12_QUERY_HEAP_DESC q{};
                q.Type=D3D12_QUERY_HEAP_TYPE_TIMESTAMP;
                q.Count=Wavefront::maxStamps;
                if(SUCCEEDED(queue->GetTimestampFrequency(&wave.frequency)) && wave.frequency &&
                   SUCCEEDED(device->CreateCommittedResource(&heapRead,D3D12_HEAP_FLAG_NONE,&descRead,
                       D3D12_RESOURCE_STATE_COPY_DEST,nullptr,IID_PPV_ARGS(&wave.ticks))))
                    device->CreateQueryHeap(&q,IID_PPV_ARGS(&wave.queries));
            }
            if(GetEnvironmentVariableW(L"REATOON_WAVE_PROBE",nullptr,0)){
                auto readHeap=makeHeapProps(D3D12_HEAP_TYPE_READBACK);
                auto probeDesc=makeBufferDesc(8192*120+12);
                device->CreateCommittedResource(&readHeap,D3D12_HEAP_FLAG_NONE,&probeDesc,
                    D3D12_RESOURCE_STATE_COPY_DEST,nullptr,IID_PPV_ARGS(&wave.probe));
            }
        }
        // Denoise Root Signature:
        //   param 0: CBV b0
        //   param 1: SRV t0 (input)
        //   param 2: SRV t1 (albedo + roughness, OR volHistory in Mode 0x380)
        //   param 3: SRV t2 (normalDepth)
        //   param 4: SRV t3 (accumSpec, OR motionVec in Mode 0x380)
        //   param 5: UAV u0 (output)
        //   param 6: SRV t4 (prevNormDepth in Mode 0x380)
        D3D12_DESCRIPTOR_RANGE1 dnRanges[6] = {};
        for (int i = 0; i < 4; ++i) {
            dnRanges[i].RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_SRV;
            dnRanges[i].NumDescriptors = 1;
            dnRanges[i].BaseShaderRegister = i;
            dnRanges[i].Flags = D3D12_DESCRIPTOR_RANGE_FLAG_DATA_VOLATILE;
        }
        dnRanges[4].RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_UAV;
        dnRanges[4].NumDescriptors = 1;
        dnRanges[4].BaseShaderRegister = 0;
        dnRanges[4].Flags = D3D12_DESCRIPTOR_RANGE_FLAG_DATA_VOLATILE;
        dnRanges[5].RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_SRV;
        dnRanges[5].NumDescriptors = 1;
        dnRanges[5].BaseShaderRegister = 4;
        dnRanges[5].Flags = D3D12_DESCRIPTOR_RANGE_FLAG_DATA_VOLATILE;

        D3D12_ROOT_PARAMETER1 dnParams[7] = {};
        dnParams[0].ParameterType = D3D12_ROOT_PARAMETER_TYPE_CBV;
        dnParams[0].Descriptor.ShaderRegister = 0;
        dnParams[0].ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;
        for (int i = 0; i < 6; ++i) {
            dnParams[i + 1].ParameterType = D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
            dnParams[i + 1].DescriptorTable.NumDescriptorRanges = 1;
            dnParams[i + 1].DescriptorTable.pDescriptorRanges = &dnRanges[i];
            dnParams[i + 1].ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;
        }
        D3D12_VERSIONED_ROOT_SIGNATURE_DESC dnRsDesc = {};
        dnRsDesc.Version = D3D_ROOT_SIGNATURE_VERSION_1_1;
        dnRsDesc.Desc_1_1.NumParameters = 7;
        dnRsDesc.Desc_1_1.pParameters = dnParams;

        rsBlob.Reset(); errBlob.Reset();
        if (FAILED(fnSerializeRS(&dnRsDesc, &rsBlob, &errBlob))) { err = "Denoise RS serialize failed"; return false; }
        if (FAILED(device->CreateRootSignature(0, rsBlob->GetBufferPointer(), rsBlob->GetBufferSize(), IID_PPV_ARGS(&denoiseRootSig)))) { err = "CreateRootSignature(DN) failed"; return false; }

        // OSL VM Pre-Pass Root Signature (optional):
        //   param 0: CBV b0 (FrameCB)
        //   param 1: SRV t0..t4 (gScene, gVertices, gIndices, gTriMatIds, gMaterials)
        //   param 2: SRV t8 (gInstanceFirstTri)
        //   param 3: SRV t9..t16 (gOslInstrs..gObjToWorld)
        //   param 4: SRV t0..space1 (bindless textures)
        //   param 5: UAV u0..u2 (gOslOutBaseLit, gOslOutNormRough, gOslOutEmitMetal)
        std::vector<uint8_t> oslDxil;
        const bool hasOslDxil = readBinaryFile(shaderDir + "\\rtx_osl_eval.dxil", oslDxil) && !oslDxil.empty();
        if (hasOslDxil) {
            D3D12_DESCRIPTOR_RANGE1 rOslScene = {};
            rOslScene.RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_SRV;
            rOslScene.NumDescriptors = 5;
            rOslScene.BaseShaderRegister = 0;
            rOslScene.Flags = D3D12_DESCRIPTOR_RANGE_FLAG_DATA_VOLATILE;

            D3D12_DESCRIPTOR_RANGE1 rOslInst = {};
            rOslInst.RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_SRV;
            rOslInst.NumDescriptors = 1;
            rOslInst.BaseShaderRegister = 8;
            rOslInst.Flags = D3D12_DESCRIPTOR_RANGE_FLAG_DATA_VOLATILE;

            D3D12_DESCRIPTOR_RANGE1 rOslData = {};
            rOslData.RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_SRV;
            rOslData.NumDescriptors = 8;
            rOslData.BaseShaderRegister = 9;
            rOslData.Flags = D3D12_DESCRIPTOR_RANGE_FLAG_DATA_VOLATILE;

            D3D12_DESCRIPTOR_RANGE1 rOslUav = {};
            rOslUav.RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_UAV;
            rOslUav.NumDescriptors = 3;
            rOslUav.BaseShaderRegister = 0;
            rOslUav.Flags = D3D12_DESCRIPTOR_RANGE_FLAG_DATA_VOLATILE;

            D3D12_ROOT_PARAMETER1 oslParams[6] = {};
            oslParams[0].ParameterType = D3D12_ROOT_PARAMETER_TYPE_CBV;
            oslParams[0].Descriptor.ShaderRegister = 0;
            oslParams[0].ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;
            D3D12_DESCRIPTOR_RANGE1 oslSceneRanges[2] = { rOslScene, sceneRanges[1] };
            const D3D12_DESCRIPTOR_RANGE1* oslRanges[5] = { oslSceneRanges, &rOslInst, &rOslData, &rBindless, &rOslUav };
            for (int i = 0; i < 5; ++i) {
                oslParams[i + 1].ParameterType = D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
                oslParams[i + 1].DescriptorTable.NumDescriptorRanges = i == 0 ? 2 : 1;
                oslParams[i + 1].DescriptorTable.pDescriptorRanges = oslRanges[i];
                oslParams[i + 1].ShaderVisibility = D3D12_SHADER_VISIBILITY_ALL;
            }
            D3D12_VERSIONED_ROOT_SIGNATURE_DESC oslRsDesc = {};
            oslRsDesc.Version = D3D_ROOT_SIGNATURE_VERSION_1_1;
            oslRsDesc.Desc_1_1.NumParameters = 6;
            oslRsDesc.Desc_1_1.pParameters = oslParams;
            oslRsDesc.Desc_1_1.NumStaticSamplers = 1;
            oslRsDesc.Desc_1_1.pStaticSamplers = &samps[0];
            rsBlob.Reset(); errBlob.Reset();
            if (SUCCEEDED(fnSerializeRS(&oslRsDesc, &rsBlob, &errBlob))) {
                device->CreateRootSignature(0, rsBlob->GetBufferPointer(), rsBlob->GetBufferSize(), IID_PPV_ARGS(&oslRootSig));
            }
        }

        // Compile all DX12 compute PSOs in parallel (heaviest megakernel first so all
        // wavefront & denoise shaders finish concurrently in its shadow).
        {
            std::vector<PsoCompileJob> jobs;
            jobs.reserve(14);
            {
                PsoCompileJob ptJob;
                ptJob.label = "rtx_pathtracer";
                ptJob.rootSig = ptRootSig.Get();
                ptJob.dst = &ptPso;
                ptJob.preloadedDxil = std::move(ptDxil);
                ptJob.optional = false;
                jobs.push_back(std::move(ptJob));
            }
            bool queuedWave = false;
            size_t waveJobStart = 0;
            size_t waveJobCount = 0;
            if (wave.root && !wave.failed) {
                static constexpr unsigned kOrder[12] = {2,3,6,11,8,9,7,1,0,4,5,10};
                std::vector<PsoCompileJob> wJobs;
                wJobs.reserve(12);
                bool allReqExist = true;
                for (unsigned idx : kOrder) {
                    std::string p = shaderDir + "\\wave" + kWaveStageNames[idx] + ".dxil";
                    std::vector<uint8_t> bytes;
                    if (!readBinaryFile(p, bytes) || bytes.empty()) {
                        if (idx != 11u) { allReqExist = false; break; }
                        continue;
                    }
                    PsoCompileJob wj;
                    wj.label = std::string("wave") + kWaveStageNames[idx];
                    wj.rootSig = wave.root.Get();
                    wj.dst = &wave.pso[idx];
                    wj.preloadedDxil = std::move(bytes);
                    wj.optional = (idx == 11u);
                    wJobs.push_back(std::move(wj));
                }
                if (allReqExist && !wJobs.empty()) {
                    queuedWave = true;
                    waveJobStart = jobs.size();
                    waveJobCount = wJobs.size();
                    for (auto& wj : wJobs) jobs.push_back(std::move(wj));
                }
            }
            const size_t dnJobIdx = jobs.size();
            {
                PsoCompileJob dnJob;
                dnJob.label = "rtx_denoise";
                dnJob.rootSig = denoiseRootSig.Get();
                dnJob.dst = &denoisePso;
                dnJob.preloadedDxil = std::move(dnDxil);
                dnJob.optional = false;
                jobs.push_back(std::move(dnJob));
            }
            if (hasOslDxil && oslRootSig) {
                PsoCompileJob oslJob;
                oslJob.label = "rtx_osl_eval";
                oslJob.rootSig = oslRootSig.Get();
                oslJob.dst = &oslPso;
                oslJob.preloadedDxil = std::move(oslDxil);
                oslJob.optional = true;
                jobs.push_back(std::move(oslJob));
            }
            compilePsoBatch(jobs);
            if (!jobs[0].ok) {
                err = "CreateComputePipelineState(PT) failed";
                return false;
            }
            if (!jobs[dnJobIdx].ok) {
                err = "CreateComputePipelineState(DN) failed";
                return false;
            }
            if (queuedWave) {
                for (size_t wi = 0; wi < waveJobCount; ++wi) {
                    const auto& wj = jobs[waveJobStart + wi];
                    if (!wj.optional && !wj.ok) {
                        wave.failed = true;
                        break;
                    }
                }
            }
        }

        // Persistent upload buffers for CBs & Lights (10 denoise slots: up to 4 spec + 5 diffuse passes)
        if (!createUploadBuffer(nullptr, sizeof(FrameCBData), frameCbBuf)) return false;
        if (!createUploadBuffer(nullptr, sizeof(DenoiseCBData) * 16, denoiseCbBuf)) return false;
        if (!createUploadBuffer(nullptr, sizeof(RtxLight) * kMaxLights, lightBuf)) return false;
        const size_t llBytes = static_cast<size_t>(kMaxLightLinkObjs) * kLightLinkWordsPerObj * sizeof(uint32_t);
        if (!createUploadBuffer(nullptr, llBytes, lightLinkBuf)) return false;
        const size_t blkBytes = static_cast<size_t>(kMaxLightBlockers) * sizeof(RtxLightBlocker);
        if (!createUploadBuffer(nullptr, blkBytes, lightBlockerBuf)) return false;
        const size_t plBytes = static_cast<size_t>(kMaxProjLayers) * sizeof(RtxWorldProjLayer);
        if (!createUploadBuffer(nullptr, plBytes, projLayerBuf)) return false;
        const size_t tdBytes = static_cast<size_t>(kMaxToonData) * sizeof(RtxToonData);
        if (!createUploadBuffer(nullptr, tdBytes, toonDataBuf)) return false;
        D3D12_RANGE zeroRange = { 0, 0 };
        frameCbBuf->Map(0, &zeroRange, reinterpret_cast<void**>(&frameCbPtr));
        denoiseCbBuf->Map(0, &zeroRange, reinterpret_cast<void**>(&denoiseCbPtr));
        lightBuf->Map(0, &zeroRange, reinterpret_cast<void**>(&lightBufPtr));
        lightLinkBuf->Map(0, &zeroRange, reinterpret_cast<void**>(&lightLinkBufPtr));
        lightBlockerBuf->Map(0, &zeroRange, reinterpret_cast<void**>(&lightBlockerBufPtr));
        projLayerBuf->Map(0, &zeroRange, reinterpret_cast<void**>(&projLayerBufPtr));
        toonDataBuf->Map(0, &zeroRange, reinterpret_cast<void**>(&toonDataBufPtr));
        if (lightLinkBufPtr) std::memset(lightLinkBufPtr, 0xFF, llBytes);
        if (lightBlockerBufPtr) std::memset(lightBlockerBufPtr, 0, blkBytes);
        if (projLayerBufPtr) std::memset(projLayerBufPtr, 0, plBytes);
        if (toonDataBufPtr) std::memset(toonDataBufPtr, 0, tdBytes);
        writeBufferSrv(kDescLights, lightBuf.Get(), kMaxLights, sizeof(RtxLight));
        writeBufferSrv(kDescLightLinkMasks, lightLinkBuf.Get(), kMaxLightLinkObjs * kLightLinkWordsPerObj, sizeof(uint32_t));
        writeBufferSrv(kDescLightBlockers, lightBlockerBuf.Get(), kMaxLightBlockers, sizeof(RtxLightBlocker));
        writeBufferSrv(kDescProjLayers, projLayerBuf.Get(), kMaxProjLayers, sizeof(RtxWorldProjLayer));
        writeBufferSrv(kDescToonData, toonDataBuf.Get(), kMaxToonData, sizeof(RtxToonData));
        // Pre-allocate initial meshLightTriBuf (4096 tris = 256 KB; grows dynamically on demand up to 262144 tris)
        meshLightTriCap = 4096u;
        if (createUploadBuffer(nullptr, static_cast<size_t>(meshLightTriCap) * sizeof(RtxMeshLightTri), meshLightTriBuf)) {
            D3D12_RANGE zMl = { 0, 0 };
            if (SUCCEEDED(meshLightTriBuf->Map(0, &zMl, reinterpret_cast<void**>(&meshLightTriBufPtr)))) {
                std::memset(meshLightTriBufPtr, 0, static_cast<size_t>(meshLightTriCap) * sizeof(RtxMeshLightTri));
            }
            writeBufferSrv(kDescMeshLightTris, meshLightTriBuf.Get(), meshLightTriCap, sizeof(RtxMeshLightTri));
        }
        // Pre-allocate small initial instanceFirstTriBuf & prevInstanceWorldBuf + dummyPrevVertBuf so t12/t17/t18 SRVs are always valid
        if (createUploadBuffer(nullptr, 64u * sizeof(uint32_t), instanceFirstTriBuf)) {
            D3D12_RANGE zIft = { 0, 0 };
            if (SUCCEEDED(instanceFirstTriBuf->Map(0, &zIft, reinterpret_cast<void**>(&instanceFirstTriPtr)))) {
                std::memset(instanceFirstTriPtr, 0, 64u * sizeof(uint32_t));
            }
            writeBufferSrv(kDescInstanceFirstTri, instanceFirstTriBuf.Get(), 64u, sizeof(uint32_t));
        }
        if (createUploadBuffer(nullptr, 64u * 12u * sizeof(float), prevInstanceWorldBuf)) {
            D3D12_RANGE zPiw = { 0, 0 };
            if (SUCCEEDED(prevInstanceWorldBuf->Map(0, &zPiw, reinterpret_cast<void**>(&prevInstanceWorldPtr))) && prevInstanceWorldPtr) {
                std::memset(prevInstanceWorldPtr, 0, 64u * 12u * sizeof(float));
                for (uint32_t ii = 0; ii < 64u; ++ii) {
                    prevInstanceWorldPtr[ii * 12u + 0u] = 1.0f;
                    prevInstanceWorldPtr[ii * 12u + 5u] = 1.0f;
                    prevInstanceWorldPtr[ii * 12u + 10u] = 1.0f;
                }
            }
            writeBufferSrv(kDescPrevInstanceWorld, prevInstanceWorldBuf.Get(), 64u, sizeof(float) * 12u);
        }
        {
            RtxVertex zeroVert = {};
            if (createUploadBuffer(&zeroVert, sizeof(RtxVertex), dummyPrevVertBuf)) {
                writeBufferSrv(kDescPrevDynVertices, dummyPrevVertBuf.Get(), 1u, sizeof(RtxVertex));
            }
        }
        // Persistent upload buffers for real-time UDIM lookup tables (t15=gUdimSets, t16=gUdimTileMap)
        const size_t udimSetBytes = static_cast<size_t>(kMaxUdimSets) * sizeof(RtxUdimSet);
        const size_t udimMapBytes = static_cast<size_t>(kMaxUdimTileEntries) * sizeof(int32_t);
        if (!createUploadBuffer(nullptr, udimSetBytes, udimSetBuf)) return false;
        if (!createUploadBuffer(nullptr, udimMapBytes, udimTileMapBuf)) return false;
        udimSetBuf->Map(0, &zeroRange, reinterpret_cast<void**>(&udimSetBufPtr));
        udimTileMapBuf->Map(0, &zeroRange, reinterpret_cast<void**>(&udimTileMapBufPtr));
        if (udimSetBufPtr) {
            RtxUdimSet* sets = reinterpret_cast<RtxUdimSet*>(udimSetBufPtr);
            for (uint32_t i = 0; i < kMaxUdimSets; ++i) {
                sets[i] = { 0, 0, 0, 0, 0u, -1, 0u, 0u };
            }
        }
        if (udimTileMapBufPtr) {
            std::memset(udimTileMapBufPtr, 0xFF, udimMapBytes); // int32(-1)
        }
        writeBufferSrv(kDescUdimSets, udimSetBuf.Get(), kMaxUdimSets, sizeof(RtxUdimSet));
        writeBufferSrv(kDescUdimTileMap, udimTileMapBuf.Get(), kMaxUdimTileEntries, sizeof(int32_t));

        // Initial minimal OSL VM & per-object transform buffers so kDescOslInstrs..kDescObjToWorld SRVs are always valid
        auto initOslBuf = [&](ComPtr<ID3D12Resource>& buf, uint8_t*& ptr, uint32_t& cap, uint32_t initCount, uint32_t elemSize, uint32_t descSlot) {
            cap = initCount;
            if (createUploadBuffer(nullptr, static_cast<size_t>(cap) * elemSize, buf)) {
                D3D12_RANGE z = { 0, 0 };
                if (SUCCEEDED(buf->Map(0, &z, reinterpret_cast<void**>(&ptr))) && ptr) {
                    std::memset(ptr, 0, static_cast<size_t>(cap) * elemSize);
                }
                writeBufferSrv(descSlot, buf.Get(), cap, elemSize);
            }
        };
        initOslBuf(oslInstrBuf, oslInstrPtr, oslInstrCap, 64u, sizeof(RtxOslInstr), kDescOslInstrs);
        initOslBuf(oslConstBuf, oslConstPtr, oslConstCap, 64u, sizeof(float) * 4u, kDescOslConsts);
        initOslBuf(oslParamBuf, oslParamPtr, oslParamCap, 128u, sizeof(float) * 4u, kDescOslParams);
        initOslBuf(oslProbeBuf, oslProbePtr, oslProbeCap, 16u, sizeof(RtxOslProbe), kDescOslProbes);
        initOslBuf(oslStageBuf, oslStagePtr, oslStageCap, 16u, sizeof(RtxOslStage), kDescOslStages);
        initOslBuf(oslBindingBuf, oslBindingPtr, oslBindingCap, 16u, sizeof(RtxOslBinding), kDescOslBindings);
        objTransformCap = 64u;
        if (createUploadBuffer(nullptr, static_cast<size_t>(objTransformCap) * 12u * sizeof(float), objInvWorldBuf) &&
            createUploadBuffer(nullptr, static_cast<size_t>(objTransformCap) * 12u * sizeof(float), objToWorldBuf)) {
            D3D12_RANGE z = { 0, 0 };
            objInvWorldBuf->Map(0, &z, reinterpret_cast<void**>(&objInvWorldPtr));
            objToWorldBuf->Map(0, &z, reinterpret_cast<void**>(&objToWorldPtr));
            if (objInvWorldPtr && objToWorldPtr) {
                std::memset(objInvWorldPtr, 0, static_cast<size_t>(objTransformCap) * 12u * sizeof(float));
                std::memset(objToWorldPtr, 0, static_cast<size_t>(objTransformCap) * 12u * sizeof(float));
                for (uint32_t oi = 0; oi < objTransformCap; ++oi) {
                    objInvWorldPtr[oi * 12u + 0u] = objToWorldPtr[oi * 12u + 0u] = 1.0f;
                    objInvWorldPtr[oi * 12u + 5u] = objToWorldPtr[oi * 12u + 5u] = 1.0f;
                    objInvWorldPtr[oi * 12u + 10u] = objToWorldPtr[oi * 12u + 10u] = 1.0f;
                }
            }
            writeBufferSrv(kDescObjInvWorld, objInvWorldBuf.Get(), objTransformCap, sizeof(float) * 12u);
            writeBufferSrv(kDescObjToWorld, objToWorldBuf.Get(), objTransformCap, sizeof(float) * 12u);
        }

        // Create 1x1 white dummy texture & dummy sky buffers so all descriptors are valid immediately
        cmdAlloc->Reset();
        cmdList->Reset(cmdAlloc.Get(), nullptr);
        uint8_t whitePx[4] = { 255, 255, 255, 255 };
        float zeroPx[4] = { 0.0f, 0.0f, 0.0f, 1.0f };
        float oneF = 1.0f;
        ComPtr<ID3D12Resource> st1, st2, st3, st4;
        createTexture2DFromData(1, 1, false, whitePx, dummyTex, st1);
        createTexture2DFromData(1, 1, true, zeroPx, skyEnvTex, st2);
        createDefaultBufferFromData(&oneF, sizeof(float), skyMargBuf, st3);
        createDefaultBufferFromData(&oneF, sizeof(float), skyCondBuf, st4);
        cmdList->Close();
        ID3D12CommandList* lists[] = { cmdList.Get() };
        queue->ExecuteCommandLists(1, lists);
        waitGpu();

        writeTexture2DSrv(kDescSkyEnv, skyEnvTex.Get(), DXGI_FORMAT_R32G32B32A32_FLOAT);
        writeBufferSrv(kDescSkyMarg, skyMargBuf.Get(), 1, sizeof(float));
        writeBufferSrv(kDescSkyCond, skyCondBuf.Get(), 1, sizeof(float));
        for (uint32_t i = 0; i < kMaxBindlessTextures; ++i) {
            writeTexture2DSrv(kDescBindlessBase + i, dummyTex.Get(), DXGI_FORMAT_R8G8B8A8_UNORM);
        }

        // Defer Intel OIDN initialization until Hybrid OIDN mode is actually needed (saves 1-3s on DLSS-RR startup!)
        cachedShaderDir = shaderDir;
        // Create the small cursor pipeline during DXR initialization, never
        // on the first user click. Missing support leaves Maya picking intact.
        ensurePickShader();
        HMODULE self = nullptr;
        wchar_t modulePath[MAX_PATH] = {};
        if (GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                               reinterpret_cast<LPCWSTR>(&findNgxDllDir), &self) &&
            GetModuleFileNameW(self, modulePath, MAX_PATH)) {
            pluginDirectory = parentDirW(modulePath);
        }
        oidnInitTried = false;

        // Optional: initialize NVIDIA DLSS 4.5+ Super Resolution & Ray Reconstruction (2nd-Gen Transformer)
        dlss.init(device.Get(), shaderDir);
        // Optional: query NVIDIA DLSS Frame Generation (DLSS 3 / DLSS 4 & 4.5 Multi Frame Generation) capabilities
        dlssFg.init(device.Get(), dlss.ngxInited, gpuInfo, shaderDir);

        available = true;
        return true;
    }

    void shutdown() {
        if (isProcessShuttingDown()) {
            dlssFg.shutdown();
            dlss.shutdown();
            oidn.shutdown();
            available = false;
            hasScene = false;
            return;
        }
        waitGpu();
        clearPlaybackCache();
        budgetAdapter.Reset();
        releaseInteropResources();
        fsr.shutdown();
        xess.shutdown();
        altTargets.releaseTargets();
        fsrFgTargets.releaseTargets();
        selectedProvider = altQuality = 0;
        temporalStatus = 0;
        dlssFg.shutdown();
        dlss.shutdown();
        oidn.shutdown();
        if (frameCbBuf && frameCbPtr) { frameCbBuf->Unmap(0, nullptr); frameCbPtr = nullptr; }
        if (denoiseCbBuf && denoiseCbPtr) { denoiseCbBuf->Unmap(0, nullptr); denoiseCbPtr = nullptr; }
        if (lightBuf && lightBufPtr) { lightBuf->Unmap(0, nullptr); lightBufPtr = nullptr; }
        if (lightLinkBuf && lightLinkBufPtr) { lightLinkBuf->Unmap(0, nullptr); lightLinkBufPtr = nullptr; }
        if (lightBlockerBuf && lightBlockerBufPtr) { lightBlockerBuf->Unmap(0, nullptr); lightBlockerBufPtr = nullptr; }
        if (projLayerBuf && projLayerBufPtr) { projLayerBuf->Unmap(0, nullptr); projLayerBufPtr = nullptr; }
        if (toonDataBuf && toonDataBufPtr) { toonDataBuf->Unmap(0, nullptr); toonDataBufPtr = nullptr; }
        if (meshLightTriBuf && meshLightTriBufPtr) { meshLightTriBuf->Unmap(0, nullptr); meshLightTriBufPtr = nullptr; }
        if (udimSetBuf && udimSetBufPtr) { udimSetBuf->Unmap(0, nullptr); udimSetBufPtr = nullptr; }
        if (udimTileMapBuf && udimTileMapBufPtr) { udimTileMapBuf->Unmap(0, nullptr); udimTileMapBufPtr = nullptr; }
        if (oslInstrBuf && oslInstrPtr) { oslInstrBuf->Unmap(0, nullptr); oslInstrPtr = nullptr; }
        if (oslConstBuf && oslConstPtr) { oslConstBuf->Unmap(0, nullptr); oslConstPtr = nullptr; }
        if (oslParamBuf && oslParamPtr) { oslParamBuf->Unmap(0, nullptr); oslParamPtr = nullptr; }
        if (oslProbeBuf && oslProbePtr) { oslProbeBuf->Unmap(0, nullptr); oslProbePtr = nullptr; }
        if (oslStageBuf && oslStagePtr) { oslStageBuf->Unmap(0, nullptr); oslStagePtr = nullptr; }
        if (oslBindingBuf && oslBindingPtr) { oslBindingBuf->Unmap(0, nullptr); oslBindingPtr = nullptr; }
        if (objInvWorldBuf && objInvWorldPtr) { objInvWorldBuf->Unmap(0, nullptr); objInvWorldPtr = nullptr; }
        if (objToWorldBuf && objToWorldPtr) { objToWorldBuf->Unmap(0, nullptr); objToWorldPtr = nullptr; }
        if (dynVbStaging && dynVbStagingPtr) { dynVbStaging->Unmap(0, nullptr); dynVbStagingPtr = nullptr; }
        if (ovVbStaging && ovVbStagingPtr) { ovVbStaging->Unmap(0, nullptr); ovVbStagingPtr = nullptr; }
        if (ovIbStaging && ovIbStagingPtr) { ovIbStaging->Unmap(0, nullptr); ovIbStagingPtr = nullptr; }
        if (ovTmStaging && ovTmStagingPtr) { ovTmStaging->Unmap(0, nullptr); ovTmStagingPtr = nullptr; }
        if (matStagingBuf && matStagingPtr) { matStagingBuf->Unmap(0, nullptr); matStagingPtr = nullptr; }
        if (staticUvStaging && staticUvStagingPtr) { staticUvStaging->Unmap(0, nullptr); staticUvStagingPtr = nullptr; }
        if (tlasInstUpload && tlasInstUploadPtr) { tlasInstUpload->Unmap(0, nullptr); tlasInstUploadPtr = nullptr; }
        if (instanceFirstTriBuf && instanceFirstTriPtr) { instanceFirstTriBuf->Unmap(0, nullptr); instanceFirstTriPtr = nullptr; }
        if (prevInstanceWorldBuf && prevInstanceWorldPtr) { prevInstanceWorldBuf->Unmap(0, nullptr); prevInstanceWorldPtr = nullptr; }
        rtSlots[0].reset(); rtSlots[1].reset(); activeRtSlot = -1;
        skyEnvTex.Reset(); skyMargBuf.Reset(); skyCondBuf.Reset();
        matTextures.clear(); matTexRevs.clear(); dummyTex.Reset();
        tlasBuf.Reset(); tlasScratch.Reset(); tlasInstUpload.Reset(); instanceFirstTriBuf.Reset();
        prevInstanceWorldBuf.Reset(); prevDynVbBuf.Reset(); dummyPrevVertBuf.Reset(); prevDynVbCap = 0;
        curInstWorlds.clear(); curInstFirstTris.clear();
        lastRenderedInstWorlds.clear(); lastRenderedInstFirstTris.clear();
        dynLayoutRendered = ovLayoutRendered = instLayoutRendered = false;
        lastRtxMvecValid = false;
        staticBlasRecords.clear(); staticBlasScratch.Reset(); absentStaticObjects.clear();
        staticTlasInstances.clear(); staticTlasFirstTri.clear(); dynTlasInstances.clear(); dynTlasFirstTri.clear();
        pendingDynRefit = false; pendingDynUvOnly = false; pendingDynStart = pendingDynCount = 0;
        pendingInstTlas = false;
        pendingOvRefit = false; pendingOvUvOnly = false; pendingOvStart = pendingOvCount = 0;
        pendingMatUpload = false; pendingMatCount = 0; matStagingCap = 0;
        pendingStaticUvPatches.clear(); staticUvStaging.Reset(); staticUvStagingCap = 0;
        dynVbStagingCap = 0; dynBlasScratchCap = 0; dynStagingSeeded = false;
        overlayVertCount = 0; ovVbStagingCap = 0; ovIbStagingCap = 0; ovTmStagingCap = 0; ovBlasScratchCap = 0; ovStagingSeeded = false;
        tlasInstanceCount = tlasInstCapacity = 0;
        tlasBufCapacity = tlasScratchCapacity = 0;
        baseTlasInstances.clear(); baseTlasFirstTri.clear(); instMeshParts.clear();
        dynBlasRecords.clear(); dynBlasScratch.Reset(); dynVbStaging.Reset();
        overlayBlasRecords.clear(); ovBlasScratch.Reset(); ovVbStaging.Reset(); ovIbStaging.Reset(); ovTmStaging.Reset();
        matStagingBuf.Reset();
        blasList.clear();
        overlayBlasList.clear();
        overlayTlasInstances.clear(); overlayTlasFirstTri.clear();
        vbHigh.Reset(); vbBuf.Reset(); ibBuf.Reset(); triMatBuf.Reset(); matBuf.Reset();
        totalVertCount = staticVertCount = dynVertCount = 0;
        frameCbBuf.Reset(); denoiseCbBuf.Reset(); lightBuf.Reset(); lightLinkBuf.Reset(); lightBlockerBuf.Reset(); projLayerBuf.Reset(); toonDataBuf.Reset();
        meshLightTriBuf.Reset(); meshLightTriCap = 0; lastMeshLightTriHash = 0;
        udimSetBuf.Reset(); udimTileMapBuf.Reset(); lastUdimTableHash = 0;
        oslInstrBuf.Reset(); oslConstBuf.Reset(); oslParamBuf.Reset(); oslProbeBuf.Reset();
        oslStageBuf.Reset(); oslBindingBuf.Reset(); objInvWorldBuf.Reset(); objToWorldBuf.Reset();
        oslInstrCap = oslConstCap = oslParamCap = oslProbeCap = oslStageCap = oslBindingCap = oslBindingCount = objTransformCap = 0;
        lastOslDataHash = lastObjTransformHash = 0;
        wave=Wavefront{};
        pickPso.Reset(); pickRoot.Reset(); pickOutput.Reset(); pickReadback.Reset();
        pickInitTried = false;
        pickOwners.clear();
        ptPso.Reset(); ptRootSig.Reset(); denoisePso.Reset(); denoiseRootSig.Reset();
        oslPso.Reset(); oslJitPso.Reset(); oslJitKey = 0ull; oslRootSig.Reset();
        descHeap.Reset();
        if (fenceEvent) { CloseHandle(fenceEvent); fenceEvent = nullptr; }
        fgCmdList.Reset(); fgCmdAlloc.Reset();
        fence.Reset(); cmdList.Reset(); cmdAlloc.Reset(); queue.Reset(); device.Reset();
        if (hD3d12) { FreeLibrary(hD3d12); hD3d12 = nullptr; }
        if (hDxgi) { FreeLibrary(hDxgi); hDxgi = nullptr; }
        available = false;
        hasScene = false;
    }

    bool uploadSkyEnv(int w, int h, const float* rgba32f) {
        if (!playbackImages.empty()) {
            waitGpu();
            playbackImages.clear();
            playbackImageBytes = 0;
        }
        if (!available || w <= 0 || h <= 0 || !rgba32f) return false;
        waitGpu();

        // Build 2D Importance Sampling CDF: weight(x,y) = luminance(x,y) * sin(theta_y)
        constexpr float kPi = 3.14159265358979323846f;
        std::vector<float> marg(static_cast<size_t>(h), 0.0f);
        std::vector<float> cond(static_cast<size_t>(w) * static_cast<size_t>(h), 0.0f);
        double totalFlux = 0.0;

        for (int y = 0; y < h; ++y) {
            float theta = (static_cast<float>(y) + 0.5f) / static_cast<float>(h) * kPi;
            float sinT = std::max(std::sin(theta), 1e-5f);
            double rowSum = 0.0;
            size_t rowOff = static_cast<size_t>(y) * static_cast<size_t>(w);
            for (int x = 0; x < w; ++x) {
                const float* p = rgba32f + (rowOff + static_cast<size_t>(x)) * 4u;
                float lum = std::max(0.2126f * p[0] + 0.7152f * p[1] + 0.0722f * p[2], 1e-5f);
                rowSum += static_cast<double>(lum) * static_cast<double>(sinT);
                cond[rowOff + static_cast<size_t>(x)] = static_cast<float>(rowSum);
            }
            if (rowSum > 0.0) {
                float invRow = static_cast<float>(1.0 / rowSum);
                for (int x = 0; x < w; ++x) cond[rowOff + static_cast<size_t>(x)] *= invRow;
                cond[rowOff + static_cast<size_t>(w - 1)] = 1.0f;
            }
            totalFlux += rowSum;
            marg[static_cast<size_t>(y)] = static_cast<float>(totalFlux);
        }
        if (totalFlux > 0.0) {
            float invTot = static_cast<float>(1.0 / totalFlux);
            for (int y = 0; y < h; ++y) marg[static_cast<size_t>(y)] *= invTot;
            marg[static_cast<size_t>(h - 1)] = 1.0f;
        }

        cmdAlloc->Reset();
        cmdList->Reset(cmdAlloc.Get(), nullptr);
        ComPtr<ID3D12Resource> stEnv, stMarg, stCond;
        skyEnvTex.Reset(); skyMargBuf.Reset(); skyCondBuf.Reset();
        bool ok = createTexture2DFromData(w, h, true, rgba32f, skyEnvTex, stEnv) &&
                  createDefaultBufferFromData(marg.data(), marg.size() * sizeof(float), skyMargBuf, stMarg) &&
                  createDefaultBufferFromData(cond.data(), cond.size() * sizeof(float), skyCondBuf, stCond);
        cmdList->Close();
        if (!ok) { err = "uploadSkyEnv GPU upload failed"; return false; }
        ID3D12CommandList* lists[] = { cmdList.Get() };
        queue->ExecuteCommandLists(1, lists);
        waitGpu();

        writeTexture2DSrv(kDescSkyEnv, skyEnvTex.Get(), DXGI_FORMAT_R32G32B32A32_FLOAT);
        writeBufferSrv(kDescSkyMarg, skyMargBuf.Get(), static_cast<uint32_t>(h), sizeof(float));
        writeBufferSrv(kDescSkyCond, skyCondBuf.Get(), static_cast<uint32_t>(w * h), sizeof(float));
        skyWidth = static_cast<uint32_t>(w);
        skyHeight = static_cast<uint32_t>(h);
        skyTotalFlux = static_cast<float>(totalFlux);
        sampleIdx = 0;
        oidnAuxDirty = true;
        nextCpuOidnTarget = 16u;
        dlssResetPending = true;
        return true;
    }

    void uploadDirtyTextures(const std::vector<RtxTextureUpload>& textures, std::vector<ComPtr<ID3D12Resource>>& keepAlive) {
        uint32_t numTex = static_cast<uint32_t>(std::min<size_t>(textures.size(), kMaxBindlessTextures));
        if (matTextures.size() < numTex) {
            matTextures.resize(numTex);
            matTexRevs.resize(numTex, 0ull);
        } else if (matTextures.size() > numTex) {
            for (uint32_t i = numTex; i < static_cast<uint32_t>(matTextures.size()); ++i) {
                writeTexture2DSrv(kDescBindlessBase + i, dummyTex.Get(), DXGI_FORMAT_R8G8B8A8_UNORM);
            }
            matTextures.resize(numTex);
            matTexRevs.resize(numTex);
        }
        struct PendingTexCopy {
            uint32_t slot = 0;
            int w = 0, h = 0;
            bool isFloat = false;
            bool preHalf = false;
            const void* src = nullptr;
            uint32_t srcPitch = 0;
            uint32_t dstPitch = 0;
            size_t stagingOffset = 0;
            size_t totalBytes = 0;
            DXGI_FORMAT fmt = DXGI_FORMAT_R8G8B8A8_UNORM;
            ComPtr<ID3D12Resource> tex;
            uint64_t revision = 0;
        };

        // First collect all dirty textures so we allocate ONE single reusable staging buffer (eliminates 140 WDDM allocs!)
        std::vector<PendingTexCopy> dirtyList;
        dirtyList.reserve(numTex);
        size_t maxSingleBytes = 0;
        size_t sumDirtyBytes = 0;
        for (uint32_t i = 0; i < numTex; ++i) {
            const auto& tu = textures[i];
            if (tu.revision != 0ull && matTexRevs[i] == tu.revision && matTextures[i]) {
                continue; // Already cached in VRAM -> 0 ms!
            }
            const bool hasHalf = tu.isFloat && (tu.rgba16f != nullptr);
            const void* src = hasHalf ? static_cast<const void*>(tu.rgba16f)
                            : (tu.isFloat ? static_cast<const void*>(tu.rgba32f) : static_cast<const void*>(tu.rgba8));
            if (tu.width > 0 && tu.height > 0 && src) {
                matTextures[i].Reset();
                PendingTexCopy jc;
                jc.slot = i;
                jc.w = tu.width;
                jc.h = tu.height;
                jc.isFloat = tu.isFloat;
                jc.preHalf = hasHalf;
                jc.src = src;
                jc.fmt = tu.isFloat ? DXGI_FORMAT_R16G16B16A16_FLOAT : DXGI_FORMAT_R8G8B8A8_UNORM;
                uint32_t bpp = tu.isFloat ? 8u : 4u;
                jc.srcPitch = static_cast<uint32_t>(jc.w) * bpp;
                jc.dstPitch = static_cast<uint32_t>(alignUp(jc.srcPitch, D3D12_TEXTURE_DATA_PITCH_ALIGNMENT));
                jc.totalBytes = static_cast<size_t>(jc.dstPitch) * static_cast<size_t>(jc.h);
                jc.revision = tu.revision;
                maxSingleBytes = std::max(maxSingleBytes, jc.totalBytes);
                sumDirtyBytes += static_cast<size_t>(alignUp(jc.totalBytes, D3D12_TEXTURE_DATA_PLACEMENT_ALIGNMENT));
                dirtyList.push_back(std::move(jc));
            } else {
                matTextures[i].Reset();
                matTexRevs[i] = 0ull;
                writeTexture2DSrv(kDescBindlessBase + i, dummyTex.Get(), DXGI_FORMAT_R8G8B8A8_UNORM);
            }
        }
        if (dirtyList.empty()) return;

        // Allocate ONE reusable staging ring buffer (up to 128 MB) mapped once for all dirty textures!
        const size_t stagingCap = std::max(maxSingleBytes, std::min<size_t>(sumDirtyBytes, 128u * 1024u * 1024u));
        ComPtr<ID3D12Resource> sharedStaging;
        uint8_t* sharedMapped = nullptr;
        D3D12_RANGE zRange = { 0, 0 };
        if (!createUploadBuffer(nullptr, stagingCap, sharedStaging) ||
            FAILED(sharedStaging->Map(0, &zRange, reinterpret_cast<void**>(&sharedMapped)))) {
            return;
        }
        auto hpTexDef = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);

        std::vector<PendingTexCopy> batchCopies;
        batchCopies.reserve(32);
        size_t batchOff = 0;

        auto flushTexBatch = [&](bool syncAndReset) {
            if (batchCopies.empty()) return;
            const size_t n = batchCopies.size();
            const unsigned numThreads = std::min<unsigned>(
                static_cast<unsigned>(n),
                std::min<unsigned>(8u, std::max<unsigned>(1u, std::thread::hardware_concurrency())));
            auto fillOne = [&](size_t idx) {
                const auto& jc = batchCopies[idx];
                uint8_t* dstPtr = sharedMapped + jc.stagingOffset;
                if (jc.isFloat && !jc.preHalf) {
                    const float* srcF = reinterpret_cast<const float*>(jc.src);
                    const size_t count = static_cast<size_t>(jc.w) * 4u;
                    for (int y = 0; y < jc.h; ++y) {
                        uint16_t* dstRow = reinterpret_cast<uint16_t*>(dstPtr + static_cast<size_t>(y) * jc.dstPitch);
                        convertFloatRowToHalfRtx(srcF + static_cast<size_t>(y) * count, dstRow, count);
                    }
                } else {
                    const uint8_t* srcB = reinterpret_cast<const uint8_t*>(jc.src);
                    if (jc.dstPitch == jc.srcPitch) {
                        std::memcpy(dstPtr, srcB, static_cast<size_t>(jc.srcPitch) * static_cast<size_t>(jc.h));
                    } else {
                        for (int y = 0; y < jc.h; ++y) {
                            std::memcpy(dstPtr + static_cast<size_t>(y) * jc.dstPitch, srcB + static_cast<size_t>(y) * jc.srcPitch, jc.srcPitch);
                        }
                    }
                }
            };
            if (numThreads > 1u) {
                std::atomic<size_t> nextIdx{ 0 };
                std::vector<std::thread> workers;
                workers.reserve(numThreads);
                for (unsigned t = 0; t < numThreads; ++t) {
                    workers.emplace_back([&]() {
                        while (true) {
                            size_t idx = nextIdx.fetch_add(1, std::memory_order_relaxed);
                            if (idx >= n) break;
                            fillOne(idx);
                        }
                    });
                }
                for (auto& w : workers) w.join();
            } else {
                for (size_t idx = 0; idx < n; ++idx) fillOne(idx);
            }
            std::vector<D3D12_RESOURCE_BARRIER> bars;
            bars.reserve(n);
            for (auto& jc : batchCopies) {
                D3D12_TEXTURE_COPY_LOCATION dstLoc = {};
                dstLoc.pResource = jc.tex.Get();
                dstLoc.Type = D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX;
                dstLoc.SubresourceIndex = 0;
                D3D12_TEXTURE_COPY_LOCATION srcLoc = {};
                srcLoc.pResource = sharedStaging.Get();
                srcLoc.Type = D3D12_TEXTURE_COPY_TYPE_PLACED_FOOTPRINT;
                srcLoc.PlacedFootprint.Offset = jc.stagingOffset;
                srcLoc.PlacedFootprint.Footprint.Format = jc.fmt;
                srcLoc.PlacedFootprint.Footprint.Width = static_cast<UINT>(jc.w);
                srcLoc.PlacedFootprint.Footprint.Height = static_cast<UINT>(jc.h);
                srcLoc.PlacedFootprint.Footprint.Depth = 1;
                srcLoc.PlacedFootprint.Footprint.RowPitch = jc.dstPitch;
                cmdList->CopyTextureRegion(&dstLoc, 0, 0, 0, &srcLoc, nullptr);
                bars.push_back(makeTransition(jc.tex.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE));
                matTextures[jc.slot] = jc.tex;
                matTexRevs[jc.slot] = jc.revision;
                writeTexture2DSrv(kDescBindlessBase + jc.slot, matTextures[jc.slot].Get(), jc.fmt);
            }
            if (!bars.empty()) {
                cmdList->ResourceBarrier(static_cast<UINT>(bars.size()), bars.data());
            }
            batchCopies.clear();
            batchOff = 0;
            if (syncAndReset) {
                cmdList->Close();
                ID3D12CommandList* batchLists[] = { cmdList.Get() };
                queue->ExecuteCommandLists(1, batchLists);
                waitGpu();
                keepAlive.clear();
                cmdAlloc->Reset();
                cmdList->Reset(cmdAlloc.Get(), nullptr);
            }
        };

        for (auto& jc : dirtyList) {
            size_t alignedOff = static_cast<size_t>(alignUp(batchOff, D3D12_TEXTURE_DATA_PLACEMENT_ALIGNMENT));
            if (!batchCopies.empty() && alignedOff + jc.totalBytes > stagingCap) {
                flushTexBatch(true);
                alignedOff = 0;
            }
            D3D12_RESOURCE_DESC td = {};
            td.Dimension = D3D12_RESOURCE_DIMENSION_TEXTURE2D;
            td.Width = static_cast<UINT64>(std::max(jc.w, 1));
            td.Height = static_cast<UINT>(std::max(jc.h, 1));
            td.DepthOrArraySize = 1;
            td.MipLevels = 1;
            td.Format = jc.fmt;
            td.SampleDesc.Count = 1;
            td.Layout = D3D12_TEXTURE_LAYOUT_UNKNOWN;
            if (SUCCEEDED(device->CreateCommittedResource(&hpTexDef, D3D12_HEAP_FLAG_NONE, &td, D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&jc.tex)))) {
                jc.stagingOffset = alignedOff;
                batchOff = alignedOff + jc.totalBytes;
                batchCopies.push_back(std::move(jc));
            } else {
                matTexRevs[jc.slot] = 0ull;
                writeTexture2DSrv(kDescBindlessBase + jc.slot, dummyTex.Get(), DXGI_FORMAT_R8G8B8A8_UNORM);
            }
        }
        flushTexBatch(false);
        sharedStaging->Unmap(0, nullptr);
        keepAlive.push_back(sharedStaging);
    }

    // Stage TLAS instance descriptors + full 32-bit per-instance triangle base table (gInstanceFirstTri t12).
    // Sets inst.InstanceID = sequential slot index (supports up to 16.7M instances AND 4.29B triangles!).
    void preparePickOwners(size_t base, const std::vector<RtxInstanceDesc>& live) {
        pickOwners.clear();
        if (base + live.size() > 65536u) return;
        pickOwners.resize(base, -1);
        for (size_t i = 0; i < live.size(); ++i) {
            const auto idx = live[i].meshIdx;
            if (idx >= instMeshParts.size()) continue;
            if (instMeshParts[idx].size() > 65536u - pickOwners.size()) {
                pickOwners.clear();
                return;
            }
            pickOwners.insert(pickOwners.end(), instMeshParts[idx].size(), static_cast<int>(i));
        }
    }

    // rtx_pick.hlsl dispatches one group centered on the pointer.
    static constexpr size_t kPickSamples = 17u * 17u; // rtx_pick.hlsl, half-pixel grid
    struct CursorHit { uint32_t instancePlusOne, packed; };
    static constexpr size_t kPickBytes = kPickSamples * sizeof(CursorHit);
    bool ensurePickShader() {
        if (pickInitTried) return pickPso.Get() != nullptr;
        pickInitTried = true;
        std::vector<uint8_t> bytes;
        if (!readBinaryFile(cachedShaderDir + "\\rtx_pick.dxil", bytes) || bytes.empty()) return false;
        if (FAILED(device->CreateRootSignature(0, bytes.data(), bytes.size(), IID_PPV_ARGS(&pickRoot)))) return false;
        auto hp = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
        auto rd = makeBufferDesc(kPickBytes, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
        if (FAILED(device->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_NONE, &rd,
                D3D12_RESOURCE_STATE_UNORDERED_ACCESS, nullptr, IID_PPV_ARGS(&pickOutput)))) return false;
        hp = makeHeapProps(D3D12_HEAP_TYPE_READBACK);
        rd = makeBufferDesc(kPickBytes);
        if (FAILED(device->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_NONE, &rd,
                D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&pickReadback)))) return false;
        D3D12_COMPUTE_PIPELINE_STATE_DESC desc = {};
        desc.pRootSignature = pickRoot.Get();
        desc.CS = {bytes.data(), bytes.size()};
        return SUCCEEDED(device->CreateComputePipelineState(&desc, IID_PPV_ARGS(&pickPso)));
    }

    bool pickSurface(const float ray[24], uint32_t& packedMaterial, int& instance) {
        if (!available || !hasScene || !tlasBuf || !triMatBuf || !instanceFirstTriBuf ||
            pendingDynRefit || pendingOvRefit || pendingInstTlas || pickOwners.empty() ||
            pickOwners.size() != tlasInstanceCount || !ensurePickShader()) return false;
        waitGpu();
        if (FAILED(cmdAlloc->Reset()) || FAILED(cmdList->Reset(cmdAlloc.Get(), pickPso.Get()))) return false;
        cmdList->SetComputeRootSignature(pickRoot.Get());
        cmdList->SetComputeRoot32BitConstants(0, 24, ray, 0);
        cmdList->SetComputeRootShaderResourceView(1, tlasBuf->GetGPUVirtualAddress());
        cmdList->SetComputeRootShaderResourceView(2, instanceFirstTriBuf->GetGPUVirtualAddress());
        cmdList->SetComputeRootShaderResourceView(3, triMatBuf->GetGPUVirtualAddress());
        cmdList->SetComputeRootUnorderedAccessView(4, pickOutput->GetGPUVirtualAddress());
        cmdList->Dispatch(1, 1, 1);
        auto toCopy = makeTransition(pickOutput.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS,
                                     D3D12_RESOURCE_STATE_COPY_SOURCE);
        cmdList->ResourceBarrier(1, &toCopy);
        cmdList->CopyBufferRegion(pickReadback.Get(), 0, pickOutput.Get(), 0, kPickBytes);
        std::swap(toCopy.Transition.StateBefore, toCopy.Transition.StateAfter);
        cmdList->ResourceBarrier(1, &toCopy);
        if (FAILED(cmdList->Close())) return false;
        ID3D12CommandList* lists[] = {cmdList.Get()};
        queue->ExecuteCommandLists(1, lists);
        waitGpu();
        void* ptr = nullptr;
        const D3D12_RANGE read = {0, kPickBytes}, written = {0, 0};
        if (FAILED(pickReadback->Map(0, &read, &ptr))) return false;
        CursorHit hits[kPickSamples];
        std::memcpy(hits, ptr, sizeof(hits));
        pickReadback->Unmap(0, &written);
        const auto& center = hits[kPickSamples / 2];
        const uint32_t slot = center.instancePlusOne - 1u;
        if (slot >= pickOwners.size()) return false;
        packedMaterial = center.packed;
        instance = pickOwners[slot];
        for (const auto& hit : hits) {
            const uint32_t other = hit.instancePlusOne - 1u;
            if (other >= pickOwners.size() || pickOwners[other] != instance) return false;
            if (instance < 0 && (hit.packed >> 16) != (packedMaterial >> 16)) return false;
        }
        return true;
    }

    bool stageTlasInstances(
        std::vector<D3D12_RAYTRACING_INSTANCE_DESC>& descs,
        const std::vector<uint32_t>& firstTris,
        bool waitBeforeRealloc = false
    ) {
        if (descs.empty() || descs.size() != firstTris.size()) return false;
        const uint32_t newCount = static_cast<uint32_t>(descs.size());
        for (uint32_t i = 0; i < newCount; ++i) {
            descs[i].InstanceID = i;
            // A panel subset can omit the entire static prefix. Never apply
            // the mask to a proxy or overlay that happens to occupy its slot.
            if (!absentStaticObjects.empty() && i < staticBlasRecords.size() &&
                descs[i].AccelerationStructure == staticTlasInstances[i].AccelerationStructure) {
                const auto id = staticBlasRecords[i].objectId;
                if (id < absentStaticObjects.size() && absentStaticObjects[id])
                    descs[i].InstanceMask = 0;
            }
        }
        if (newCount > tlasInstCapacity || !tlasInstUpload || !tlasInstUploadPtr || !instanceFirstTriBuf || !instanceFirstTriPtr || !prevInstanceWorldBuf || !prevInstanceWorldPtr) {
            if (waitBeforeRealloc) waitGpu();
            if (tlasInstUpload && tlasInstUploadPtr) { tlasInstUpload->Unmap(0, nullptr); tlasInstUploadPtr = nullptr; }
            if (instanceFirstTriBuf && instanceFirstTriPtr) { instanceFirstTriBuf->Unmap(0, nullptr); instanceFirstTriPtr = nullptr; }
            if (prevInstanceWorldBuf && prevInstanceWorldPtr) { prevInstanceWorldBuf->Unmap(0, nullptr); prevInstanceWorldPtr = nullptr; }
            tlasInstUpload.Reset();
            instanceFirstTriBuf.Reset();
            prevInstanceWorldBuf.Reset();
            tlasInstCapacity = std::max<uint32_t>(newCount * 2u, 64u);
            if (!createUploadBuffer(nullptr, static_cast<size_t>(tlasInstCapacity) * sizeof(D3D12_RAYTRACING_INSTANCE_DESC), tlasInstUpload) ||
                !createUploadBuffer(nullptr, static_cast<size_t>(tlasInstCapacity) * 2u * sizeof(uint32_t), instanceFirstTriBuf) ||
                !createUploadBuffer(nullptr, static_cast<size_t>(tlasInstCapacity) * sizeof(float) * 12u, prevInstanceWorldBuf)) {
                tlasInstCapacity = 0;
                return false;
            }
            D3D12_RANGE zRange = { 0, 0 };
            if (FAILED(tlasInstUpload->Map(0, &zRange, reinterpret_cast<void**>(&tlasInstUploadPtr))) || !tlasInstUploadPtr ||
                FAILED(instanceFirstTriBuf->Map(0, &zRange, reinterpret_cast<void**>(&instanceFirstTriPtr))) || !instanceFirstTriPtr ||
                FAILED(prevInstanceWorldBuf->Map(0, &zRange, reinterpret_cast<void**>(&prevInstanceWorldPtr))) || !prevInstanceWorldPtr) {
                tlasInstCapacity = 0;
                return false;
            }
            std::memset(prevInstanceWorldPtr, 0, static_cast<size_t>(tlasInstCapacity) * sizeof(float) * 12u);
            for (uint32_t ii = 0; ii < tlasInstCapacity; ++ii) {
                prevInstanceWorldPtr[ii * 12u + 0u] = 1.0f;
                prevInstanceWorldPtr[ii * 12u + 5u] = 1.0f;
                prevInstanceWorldPtr[ii * 12u + 10u] = 1.0f;
            }
            // Keep the first-triangle indices in the original slots (also read
            // by OSL and ink). The second half stores the per-instance ray masks.
            writeBufferSrv(kDescInstanceFirstTri, instanceFirstTriBuf.Get(), 2u * tlasInstCapacity, sizeof(uint32_t));
            writeBufferSrv(kDescPrevInstanceWorld, prevInstanceWorldBuf.Get(), tlasInstCapacity, sizeof(float) * 12u);
        }
        // Hash the CPU descriptors, never read write-combined upload memory.
        playbackInstances = 1469598103934665603ULL;
        const auto* raw = reinterpret_cast<const unsigned char*>(descs.data());
        for (size_t i=0; i<size_t(newCount)*sizeof(D3D12_RAYTRACING_INSTANCE_DESC); i+=8) {
            uint64_t word;
            std::memcpy(&word, raw+i, 8);
            playbackInstances = (playbackInstances ^ word)*1099511628211ULL;
        }
        for (auto first : firstTris) playbackInstances = (playbackInstances ^ first)*1099511628211ULL;
        std::memcpy(tlasInstUploadPtr, descs.data(), static_cast<size_t>(newCount) * sizeof(D3D12_RAYTRACING_INSTANCE_DESC));
        std::memcpy(instanceFirstTriPtr, firstTris.data(), static_cast<size_t>(newCount) * sizeof(uint32_t));
        curInstWorlds.resize(newCount);
        hasNonShadowCasters = false;
        for (uint32_t i = 0; i < newCount; ++i) {
            const uint32_t mask = descs[i].InstanceMask;
            instanceFirstTriPtr[tlasInstCapacity + i] = mask;
            hasNonShadowCasters |= ((mask & 0x06u) == 0x04u);
            std::memcpy(curInstWorlds[i].data(), &descs[i].Transform[0][0], sizeof(float) * 12u);
        }
        curInstFirstTris = firstTris;
        tlasInstanceCount = newCount;
        return true;
    }

    bool uploadScene(const RtxSceneUpload& scene) {
        if (!available) return false;
        waitGpu();
        clearPlaybackCache();
        hasScene = false;
        if (dynVbStaging && dynVbStagingPtr) { dynVbStaging->Unmap(0, nullptr); dynVbStagingPtr = nullptr; }
        if (tlasInstUpload && tlasInstUploadPtr) { tlasInstUpload->Unmap(0, nullptr); tlasInstUploadPtr = nullptr; }
        if (instanceFirstTriBuf && instanceFirstTriPtr) { instanceFirstTriBuf->Unmap(0, nullptr); instanceFirstTriPtr = nullptr; }
        if (prevInstanceWorldBuf && prevInstanceWorldPtr) { prevInstanceWorldBuf->Unmap(0, nullptr); prevInstanceWorldPtr = nullptr; }
        prevDynVbBuf.Reset();
        prevDynVbCap = 0;
        dynLayoutRendered = ovLayoutRendered = instLayoutRendered = false;
        curInstWorlds.clear(); curInstFirstTris.clear();
        lastRenderedInstWorlds.clear(); lastRenderedInstFirstTris.clear();
        lastRtxMvecValid = false;
        rtSlots[0].hasVolHistory = false;
        rtSlots[1].hasVolHistory = false;
        dynVbStaging.Reset();
        dynVbStagingCap = 0;
        dynStagingSeeded = false;
        tlasSupportsRefit = false;
        tlasRefitCount = 0;
        dynBlasRecords.clear();
        dynBlasScratch.Reset();
        dynBlasScratchCap = 0;
        staticBlasRecords.clear();
        absentStaticObjects.clear();
        staticBlasScratch.Reset();
        staticTlasInstances.clear();
        staticTlasFirstTri.clear();
        dynTlasInstances.clear();
        dynTlasFirstTri.clear();
        pendingDynRefit = false;
        pendingDynStart = pendingDynCount = 0;
        blasList.clear();
        overlayBlasList.clear();
        overlayBlasRecords.clear();
        overlayTlasInstances.clear();
        overlayTlasFirstTri.clear();
        tlasBuf.Reset();
        tlasScratch.Reset();
        tlasInstUpload.Reset();
        instanceFirstTriBuf.Reset();
        prevInstanceWorldBuf.Reset();
        tlasInstanceCount = tlasInstCapacity = 0;
        tlasBufCapacity = tlasScratchCapacity = 0;
        baseTlasInstances.clear();
        baseTlasFirstTri.clear();
        instMeshParts.clear();
        vbHigh.Reset(); vbBuf.Reset();
        ibBuf.Reset();
        triMatBuf.Reset();
        matBuf.Reset();
        totalVertCount = staticVertCount = dynVertCount = 0;
        dynVertStart = dynIdxStart = dynTriStart = 0;
        dynVertCap = dynIdxCap = dynTriCap = 0;

        // Zero-copy span table over all scene groups (avoids multi-GB CPU copies on 35M+ tri proxy scenes!)
        struct GroupSpan {
            const RtxGeometryGroup* grp = nullptr;
            uint32_t vBase = 0;
            uint32_t matBase = 0; // non-zero for zero-copy borrowed proxy assets
        };
        struct SubGeom {
            uint32_t objectId = 0;
            uint32_t firstIndex;
            uint32_t indexCount;
            uint32_t firstTri;
            uint32_t minVert;
            uint32_t maxVert;
            uint8_t instanceMask;
            bool opaque;
            bool isDynamic;
            int32_t instMeshIdx; // -1 for scene base groups; >=0 for instanced prototype asset
            const RtxGeometryGroup* source;
            const uint32_t* sourceIndices;
        };

        std::vector<GroupSpan> spans;
        std::vector<SubGeom> subGeoms;
        uint64_t curVerts = 0ull;
        uint64_t curIndices = 0ull;
        uint64_t curTris = 0ull;

        auto planGroup = [&](const RtxGeometryGroup* grp, uint8_t mask, bool isDynamic, int32_t instMeshIdx, uint32_t matBase) {
            if (!grp || grp->sourceVertices().empty()) return;
            GroupSpan sp;
            sp.grp = grp;
            sp.vBase = static_cast<uint32_t>(curVerts);
            sp.matBase = matBase;
            spans.push_back(sp);
            curVerts += grp->sourceVertices().size();

            auto planPart = [&](RtxInputSpan<uint32_t> idxList, const std::vector<uint32_t>& matList, bool isOpaque) {
                if (idxList.size() < 3 || matList.empty()) return;
                const size_t totalTris = std::min(idxList.size() / 3u, matList.size());
                // Chunk huge static groups (>2M tris) into ~2M-tri BLAS slices:
                // keeps VB/IB/TriMat layout 100% identical while slashing peak BLAS scratch & per-delete refit/rebuild cost!
                const size_t kMaxStaticBlasTris = 2000000u;
                // Large proxy prototypes also support multiple parts. Bound scratch
                // and pre-compaction allocations for forests and district blocks.
                const bool doChunk = ((!isDynamic || curVerts > kHighStart) && totalTris > kMaxStaticBlasTris);
                const size_t stepTris = doChunk ? kMaxStaticBlasTris : totalTris;
                // Preserve vertex, index and material offsets. Give each
                // static object its own instance mask, including both parts
                // of mixed opacity meshes and all chunks of a giant mesh.
                for (size_t tOff = 0; tOff < totalTris;) {
                    size_t tCnt = std::min(stepTris, totalTris - tOff);
                    uint32_t objectId = 0;
                    if (!isDynamic && instMeshIdx < 0) {
                        objectId = matList[tOff] >> 16;
                        size_t end = tOff + 1;
                        while (end < tOff + tCnt && (matList[end] >> 16) == objectId) ++end;
                        tCnt = end - tOff;
                    }
                    uint32_t minV = UINT32_MAX;
                    uint32_t maxV = 0u;
                    if (instMeshIdx < 0 || curVerts > kHighStart) {
                        const uint32_t* pIdx = idxList.data() + tOff * 3u;
                        const size_t nIdx = tCnt * 3u;
                        for (size_t k = 0; k < nIdx; ++k) {
                            uint32_t gv = pIdx[k] + sp.vBase;
                            if (gv < minV) minV = gv;
                            if (gv > maxV) maxV = gv;
                        }
                    } else {
                        minV = sp.vBase;
                        maxV = sp.vBase + static_cast<uint32_t>(grp->sourceVertices().size()) - 1;
                    }
                    SubGeom sg = {};
                    sg.firstIndex = static_cast<uint32_t>(curIndices + tOff * 3u);
                    sg.indexCount = static_cast<uint32_t>(tCnt * 3u);
                    sg.firstTri = static_cast<uint32_t>(curTris + tOff);
                    sg.minVert = (minV <= maxV) ? minV : sp.vBase;
                    sg.maxVert = (minV <= maxV) ? maxV : sp.vBase;
                    sg.instanceMask = mask;
                    sg.opaque = isOpaque;
                    sg.isDynamic = isDynamic;
                    sg.instMeshIdx = instMeshIdx;
                    sg.source = grp;
                    sg.sourceIndices = idxList.data() + tOff * 3u;
                    sg.objectId = objectId;
                    subGeoms.push_back(sg);
                    tOff += tCnt;
                }
                curIndices += idxList.size();
                curTris += matList.size();
            };
            planPart(grp->sourceIndices(true), grp->opaqueTriMats, true);
            planPart(grp->sourceIndices(false), grp->nonOpaqueTriMats, false);
        };

        planGroup(&scene.groupBoth, 0x07u, false, -1, 0u);
        planGroup(&scene.groupShadowOnly, 0x06u, false, -1, 0u);
        planGroup(&scene.groupPrimaryOnly, 0x05u, false, -1, 0u);
        staticVertCount = static_cast<uint32_t>(curVerts);
        const uint64_t staticTriTotal = curTris;

        instMeshParts.resize(scene.instanceMeshes.size());
        for (size_t mi = 0; mi < scene.instanceMeshes.size(); ++mi) {
            const auto& im = scene.instanceMeshes[mi];
            const RtxGeometryGroup* gPtr = im.extGeom ? im.extGeom : &im.geom;
            planGroup(gPtr, 0x07u, false, static_cast<int32_t>(mi), im.extGeom ? im.extMatBase : 0u);
        }

        dynVertStart = static_cast<uint32_t>(curVerts);
        dynIdxStart = static_cast<uint32_t>(curIndices);
        dynTriStart = static_cast<uint32_t>(curTris);

        planGroup(&scene.dynGroupBoth, 0x07u, true, -1, 0u);
        planGroup(&scene.dynGroupShadowOnly, 0x06u, true, -1, 0u);
        planGroup(&scene.dynGroupPrimaryOnly, 0x05u, true, -1, 0u);
        // Check the full 64-bit running counts before using any narrowed offsets.
        if (curVerts > kMaxSceneVertices || curIndices >= (1ull << 29) || curTris >= (1ull << 29)) {
            err = "RTX geometry capacity exceeded (" + std::to_string(curVerts) + " verts, " + std::to_string(curTris) + " tris)";
            return false;
        }
        dynVertCount = static_cast<uint32_t>(curVerts) - dynVertStart;
        const uint32_t dynIdxCount = static_cast<uint32_t>(curIndices) - dynIdxStart;
        const uint32_t dynTriCount = static_cast<uint32_t>(curTris) - dynTriStart;
        totalVertCount = static_cast<uint32_t>(curVerts);

        if (curVerts == 0ull || curIndices == 0ull || subGeoms.empty()) {
            err = "Empty RTX scene geometry";
            return false;
        }

        std::vector<RtxMaterial> mats = scene.materials;
        if (mats.empty()) {
            RtxMaterial def = {};
            def.baseColor[0] = def.baseColor[1] = def.baseColor[2] = 0.5f;
            def.baseWeight = 0.8f;
            def.specIOR = 1.5f;
            def.opacity = 1.0f;
            def.baseTexIdx = def.pbrTexIdx = def.opacityTexIdx = def.normalTexIdx = def.emissionTexIdx = def.detailTexIdx = def.sssTexIdx = def.transTexIdx = def.coatTexIdx = def.transProjLayer = -1;
            mats.push_back(def);
        }

        const bool hugeScene = (curTris > 5000000ull || curVerts > 15000000ull);
        dynVertCap = std::max<uint32_t>(dynVertCount * 2u, hugeScene ? 65536u : 262144u);
        dynIdxCap = std::max<uint32_t>(dynIdxCount * 2u, hugeScene ? 196608u : 786432u);
        dynTriCap = std::max<uint32_t>(dynTriCount * 2u, hugeScene ? 65536u : 262144u);
        const uint32_t kOverlayVertReserve = hugeScene ? 262144u : 131072u;
        const uint32_t kOverlayIdxReserve = hugeScene ? 786432u : 393216u;
        const uint32_t kOverlayTriReserve = hugeScene ? 262144u : 131072u;
        overlayVertStart = dynVertStart + dynVertCap;
        overlayIdxStart = dynIdxStart + dynIdxCap;
        overlayTriStart = dynTriStart + dynTriCap;
        vbCapVerts = overlayVertStart + kOverlayVertReserve;
        ibCapIndices = overlayIdxStart + kOverlayIdxReserve;
        tmCapTris = overlayTriStart + kOverlayTriReserve;
        matCapCount = std::max<uint32_t>(static_cast<uint32_t>(mats.size()) + 128u, 512u);
        overlayBlasList.clear();
        overlayTlasInstances.clear();
        overlayTlasFirstTri.clear();

        const uint64_t vbBytesTotal = static_cast<uint64_t>(vbCapVerts) * sizeof(RtxVertex);
        const uint64_t ibBytesTotal = static_cast<uint64_t>(ibCapIndices) * sizeof(uint32_t);
        const uint64_t tmBytesTotal = static_cast<uint64_t>(tmCapTris) * sizeof(uint32_t);
        const uint64_t matBytesTotal = static_cast<uint64_t>(matCapCount) * sizeof(RtxMaterial);
        if (vbCapVerts > kMaxSceneVertices || ibBytesTotal >= 2147483648ull || tmBytesTotal >= 2147483648ull ||
            vbCapVerts - dynVertStart > kVertexPageSize) {
            err = "RTX vertex page, motion history or index capacity exceeded (" + std::to_string(curVerts) + " verts, " + std::to_string(curTris) + " tris)";
            return false;
        }

        // Phase 1: Allocate DEFAULT-heap geometry buffers & stream via ONE reusable 128MB UPLOAD staging buffer!
        // Eliminates 3-4GB simultaneous staging spikes on 35M+ triangle scenes.
        auto hpDef = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
        HRESULT lastAllocHr = S_OK;
        auto makeDefBuf = [&](uint64_t bytes, ComPtr<ID3D12Resource>& out) -> bool {
            auto rd = makeBufferDesc(std::max<uint64_t>(bytes, 256u));
            lastAllocHr = device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rd, D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&out));
            return SUCCEEDED(lastAllocHr);
        };
        auto tryAllocGeom = [&]() -> bool {
            vbHigh.Reset(); vbBuf.Reset(); ibBuf.Reset(); triMatBuf.Reset(); matBuf.Reset();
            return makeDefBuf(std::min<uint64_t>(vbBytesTotal, uint64_t(kHighStart) * sizeof(RtxVertex)), vbBuf) &&
                   allocateHighVertices(vbCapVerts, vbHigh, lastAllocHr) &&
                   makeDefBuf(ibBytesTotal, ibBuf) &&
                   makeDefBuf(tmBytesTotal, triMatBuf) &&
                   makeDefBuf(matBytesTotal, matBuf);
        };
        if (!tryAllocGeom()) {
            // OOM recovery on 12GB GPUs: release optional DLSS-G feature & cached RTs & tighten dynamic/overlay reserves, then retry once!
            waitGpu();
            dlssFg.releaseFeature();
            rtSlots[0].reset();
            rtSlots[1].reset();
            activeRtSlot = -1;
            dynVertCap = std::max<uint32_t>(dynVertCount + 4096u, 16384u);
            dynIdxCap = std::max<uint32_t>(dynIdxCount + 12288u, 49152u);
            dynTriCap = std::max<uint32_t>(dynTriCount + 4096u, 16384u);
            overlayVertStart = dynVertStart + dynVertCap;
            overlayIdxStart = dynIdxStart + dynIdxCap;
            overlayTriStart = dynTriStart + dynTriCap;
            vbCapVerts = overlayVertStart + 4096u;
            ibCapIndices = overlayIdxStart + 12288u;
            tmCapTris = overlayTriStart + 4096u;
            uint64_t retryVbBytes = static_cast<uint64_t>(vbCapVerts) * sizeof(RtxVertex);
            uint64_t retryIbBytes = static_cast<uint64_t>(ibCapIndices) * sizeof(uint32_t);
            uint64_t retryTmBytes = static_cast<uint64_t>(tmCapTris) * sizeof(uint32_t);
            vbHigh.Reset(); vbBuf.Reset(); ibBuf.Reset(); triMatBuf.Reset(); matBuf.Reset();
            if (!(makeDefBuf(std::min<uint64_t>(retryVbBytes, uint64_t(kHighStart) * sizeof(RtxVertex)), vbBuf) &&
                  allocateHighVertices(vbCapVerts, vbHigh, lastAllocHr) &&
                  makeDefBuf(retryIbBytes, ibBuf) &&
                  makeDefBuf(retryTmBytes, triMatBuf) &&
                  makeDefBuf(matBytesTotal, matBuf))) {
                HRESULT remHr = device->GetDeviceRemovedReason();
                char ebuf[256];
                std::snprintf(
                    ebuf, sizeof(ebuf),
                    "Failed allocating RTX DEFAULT geometry buffers (hr=0x%08X removed=0x%08X vb=%uMB ib=%uMB tm=%uMB verts=%llu tris=%llu)",
                    static_cast<unsigned>(lastAllocHr),
                    static_cast<unsigned>(remHr),
                    static_cast<unsigned>(retryVbBytes / (1024ull * 1024ull)),
                    static_cast<unsigned>(retryIbBytes / (1024ull * 1024ull)),
                    static_cast<unsigned>(retryTmBytes / (1024ull * 1024ull)),
                    static_cast<unsigned long long>(curVerts),
                    static_cast<unsigned long long>(curTris)
                );
                err = ebuf;
                return false;
            }
        }

        const size_t kChunkBytes = 128ull * 1024ull * 1024ull;
        const size_t rawPayload = static_cast<size_t>(
            std::min<uint64_t>(kChunkBytes, std::max<uint64_t>({ vbBytesTotal, ibBytesTotal, tmBytesTotal, matBytesTotal, 65536ull }))
        );
        ComPtr<ID3D12Resource> chunkStaging;
        uint8_t* chunkPtr = nullptr;
        if (!createUploadBuffer(nullptr, rawPayload, chunkStaging)) {
            err = "Failed allocating RTX chunk staging buffer";
            return false;
        }
        {
            D3D12_RANGE zR = { 0, 0 };
            if (FAILED(chunkStaging->Map(0, &zR, reinterpret_cast<void**>(&chunkPtr))) || !chunkPtr) {
                err = "Failed mapping RTX chunk staging buffer";
                return false;
            }
        }

        cmdAlloc->Reset();
        cmdList->Reset(cmdAlloc.Get(), nullptr);
        size_t chunkOff = 0;

        auto flushChunk = [&](bool resetCmd) {
            cmdList->Close();
            ID3D12CommandList* lists[] = { cmdList.Get() };
            queue->ExecuteCommandLists(1, lists);
            waitGpu();
            chunkOff = 0;
            if (resetCmd) {
                cmdAlloc->Reset();
                cmdList->Reset(cmdAlloc.Get(), nullptr);
            }
        };

        auto streamCopyRaw = [&](ID3D12Resource* dstBuf, uint64_t dstByteOff, const void* src, size_t bytes) {
            const uint8_t* sPtr = static_cast<const uint8_t*>(src);
            size_t rem = bytes;
            uint64_t dOff = dstByteOff;
            while (rem > 0) {
                size_t space = rawPayload - chunkOff;
                if (space == 0) {
                    flushChunk(true);
                    space = rawPayload;
                }
                size_t take = std::min(rem, space);
                std::memcpy(chunkPtr + chunkOff, sPtr, take);
                if (dstBuf == vbBuf.Get()) {
                    copyVertexRange(cmdList.Get(), dstBuf, vbHigh.Get(), dOff, chunkStaging.Get(), chunkOff, take);
                } else {
                    cmdList->CopyBufferRegion(dstBuf, dOff, chunkStaging.Get(), chunkOff, take);
                }
                chunkOff += take;
                sPtr += take;
                dOff += take;
                rem -= take;
            }
        };

        auto streamCopyUint32Offset = [&](ID3D12Resource* dstBuf, uint64_t dstByteOff, const uint32_t* src, size_t count, uint32_t addVal) {
            if (count == 0) return;
            if (addVal == 0u) {
                streamCopyRaw(dstBuf, dstByteOff, src, count * sizeof(uint32_t));
                return;
            }
            size_t pos = 0;
            uint64_t dOff = dstByteOff;
            while (pos < count) {
                chunkOff = (chunkOff + 3ull) & ~3ull;
                if (chunkOff + sizeof(uint32_t) > rawPayload) {
                    flushChunk(true);
                }
                size_t maxElems = (rawPayload - chunkOff) / sizeof(uint32_t);
                size_t take = std::min(count - pos, maxElems);
                uint32_t* out32 = reinterpret_cast<uint32_t*>(chunkPtr + chunkOff);
                for (size_t i = 0; i < take; ++i) {
                    out32[i] = src[pos + i] + addVal;
                }
                const size_t bytes = take * sizeof(uint32_t);
                cmdList->CopyBufferRegion(dstBuf, dOff, chunkStaging.Get(), chunkOff, bytes);
                chunkOff += bytes;
                dOff += bytes;
                pos += take;
            }
        };

        // Stream vertices, indices (with vBase added on the fly), triMats (with matBase added on the fly), and materials
        uint64_t vbOff = 0ull, ibOff = 0ull, tmOff = 0ull;
        for (const auto& sp : spans) {
            const auto& g = *sp.grp;
            const size_t vBytes = g.sourceVertices().size() * sizeof(RtxVertex);
            streamCopyRaw(vbBuf.Get(), vbOff, g.sourceVertices().data(), vBytes);
            vbOff += vBytes;

            if (g.sourceIndices(true).size() >= 3 && !g.opaqueTriMats.empty()) {
                streamCopyUint32Offset(ibBuf.Get(), ibOff, g.sourceIndices(true).data(), g.sourceIndices(true).size(), sp.vBase);
                ibOff += g.sourceIndices(true).size() * sizeof(uint32_t);
                streamCopyUint32Offset(triMatBuf.Get(), tmOff, g.opaqueTriMats.data(), g.opaqueTriMats.size(), sp.matBase);
                tmOff += g.opaqueTriMats.size() * sizeof(uint32_t);
            }
            if (g.sourceIndices(false).size() >= 3 && !g.nonOpaqueTriMats.empty()) {
                streamCopyUint32Offset(ibBuf.Get(), ibOff, g.sourceIndices(false).data(), g.sourceIndices(false).size(), sp.vBase);
                ibOff += g.sourceIndices(false).size() * sizeof(uint32_t);
                streamCopyUint32Offset(triMatBuf.Get(), tmOff, g.nonOpaqueTriMats.data(), g.nonOpaqueTriMats.size(), sp.matBase);
                tmOff += g.nonOpaqueTriMats.size() * sizeof(uint32_t);
            }
        }
        streamCopyRaw(matBuf.Get(), 0ull, mats.data(), mats.size() * sizeof(RtxMaterial));

        D3D12_RESOURCE_BARRIER geomToSrv[4] = {
            makeTransition(vbBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
            makeTransition(ibBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
            makeTransition(triMatBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
            makeTransition(matBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE)
        };
        cmdList->ResourceBarrier(4, geomToSrv);
        flushChunk(true);
        chunkStaging->Unmap(0, nullptr);
        chunkPtr = nullptr;
        chunkStaging.Reset(); // Immediately free 128MB staging before textures & BLAS!

        // Phase 2: Upload dirty textures and immediately free texture staging before BLAS build
        {
            std::vector<ComPtr<ID3D12Resource>> texKeepAlive;
            uploadDirtyTextures(scene.textures, texKeepAlive);
            if (!texKeepAlive.empty()) {
                cmdList->Close();
                ID3D12CommandList* tLists[] = { cmdList.Get() };
                queue->ExecuteCommandLists(1, tLists);
                waitGpu();
                texKeepAlive.clear();
                cmdAlloc->Reset();
                cmdList->Reset(cmdAlloc.Get(), nullptr);
            }
        }

        // Phase 3: Build & Compact BLASes sequentially reusing ONE shared scratch buffer!
        // Chunks <= 2M tris allow fast 1ms in-place NaN-retirement refit up to 8M static tris;
        // > 8M static tris compact chunks to save ~45% VRAM and rebuild ONLY the single affected chunk (~15ms) on delete!
        const bool allowStaticUpdate = (!vbHigh && staticTriTotal <= 8000000ull);
        uint64_t maxBuildScratch = 0ull;
        uint64_t maxDynUpdateScratch = 0ull;
        uint64_t maxStaticUpdateScratch = 0ull;

        struct BlasPlan {
            D3D12_RAYTRACING_GEOMETRY_DESC gd;
            D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_INPUTS inputs;
            D3D12_RAYTRACING_ACCELERATION_STRUCTURE_PREBUILD_INFO info;
            bool tryCompact;
        };
        // A BLAS input needs one contiguous vertex address. For a part touching
        // the second resource, gather its triangle positions in original index
        // order. Shader indices, materials, primitive IDs and UVs stay global.
        // This also handles triangles whose own corners occupy different pages.
        uint32_t maxBuildCorners = 0;
        for (const auto& sg : subGeoms)
            if (sg.maxVert >= kHighStart) maxBuildCorners = std::max(maxBuildCorners, sg.indexCount);
        ComPtr<ID3D12Resource> buildCorners;
        if (maxBuildCorners && !createUploadBuffer(nullptr, size_t(maxBuildCorners)*12, buildCorners)) {
            cmdList->Close();
            err = "Failed allocating RTX split geometry staging";
            return false;
        }
        std::vector<BlasPlan> blasPlans(subGeoms.size());
        for (size_t si = 0; si < subGeoms.size(); ++si) {
            const auto& sg = subGeoms[si];
            auto& bp = blasPlans[si];
            bp.gd = {};
            bp.gd.Type = D3D12_RAYTRACING_GEOMETRY_TYPE_TRIANGLES;
            bp.gd.Flags = sg.opaque ? D3D12_RAYTRACING_GEOMETRY_FLAG_OPAQUE : D3D12_RAYTRACING_GEOMETRY_FLAG_NONE;
            bp.gd.Triangles.VertexBuffer.StartAddress = vbBuf->GetGPUVirtualAddress();
            bp.gd.Triangles.VertexBuffer.StrideInBytes = sizeof(RtxVertex);
            // Pin static/instMesh BLASes to dynVertStart and dynamic BLASes to overlayVertStart so
            // dynamically growing the overlay tail (vbCapVerts) NEVER violates DXR 1.1 PERFORM_UPDATE!
            bp.gd.Triangles.VertexCount = sg.isDynamic ? std::max(overlayVertStart, 1u) : std::max(dynVertStart, 1u);
            bp.gd.Triangles.VertexFormat = DXGI_FORMAT_R32G32B32_FLOAT;
            bp.gd.Triangles.IndexBuffer = ibBuf->GetGPUVirtualAddress() + static_cast<uint64_t>(sg.firstIndex) * sizeof(uint32_t);
            bp.gd.Triangles.IndexCount = sg.indexCount;
            bp.gd.Triangles.IndexFormat = DXGI_FORMAT_R32_UINT;
            bp.gd.Triangles.VertexCount = std::min(bp.gd.Triangles.VertexCount, kHighStart);
            if (sg.maxVert >= kHighStart) {
                bp.gd.Triangles.VertexBuffer.StartAddress = buildCorners->GetGPUVirtualAddress();
                bp.gd.Triangles.VertexBuffer.StrideInBytes = 12;
                bp.gd.Triangles.VertexCount = sg.indexCount;
                bp.gd.Triangles.IndexBuffer = 0;
                bp.gd.Triangles.IndexCount = 0;
                bp.gd.Triangles.IndexFormat = DXGI_FORMAT_UNKNOWN;
            }

            bp.inputs = {};
            bp.inputs.Type = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_TYPE_BOTTOM_LEVEL;
            bp.tryCompact = false;
            if (sg.isDynamic) {
                bp.inputs.Flags = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_ALLOW_UPDATE |
                                  D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PREFER_FAST_BUILD;
            } else if (sg.instMeshIdx < 0 && allowStaticUpdate) {
                // Never compact updatable static BLASes: DXR 1.1 in-place PERFORM_UPDATE (used for
                // NaN-retiring static meshes on Isolate Select / Hide / Move) requires exact build-flag
                // match and uncompacted ResultDataMaxSizeInBytes!
                bp.inputs.Flags = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_ALLOW_UPDATE |
                                  D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PREFER_FAST_TRACE;
                bp.tryCompact = false;
            } else {
                bp.inputs.Flags = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PREFER_FAST_TRACE |
                                  D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_ALLOW_COMPACTION;
                bp.tryCompact = (sg.indexCount >= 300000u);
            }
            bp.inputs.NumDescs = 1;
            bp.inputs.DescsLayout = D3D12_ELEMENTS_LAYOUT_ARRAY;
            bp.inputs.pGeometryDescs = &bp.gd;

            bp.info = {};
            device->GetRaytracingAccelerationStructurePrebuildInfo(&bp.inputs, &bp.info);
            maxBuildScratch = std::max<uint64_t>(maxBuildScratch, bp.info.ScratchDataSizeInBytes);
            if (sg.isDynamic) {
                maxDynUpdateScratch = std::max<uint64_t>(maxDynUpdateScratch, std::max(bp.info.UpdateScratchDataSizeInBytes, bp.info.ScratchDataSizeInBytes));
            } else if (sg.instMeshIdx < 0 && allowStaticUpdate) {
                maxStaticUpdateScratch = std::max<uint64_t>(maxStaticUpdateScratch, bp.info.UpdateScratchDataSizeInBytes);
            }
        }

        ComPtr<ID3D12Resource> sharedScratch, compactInfoBuf, compactInfoRb;
        {
            auto rdScratch = makeBufferDesc(std::max<uint64_t>(maxBuildScratch, 4096u), D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
            auto rdCompInfo = makeBufferDesc(256u, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
            auto hpRb = makeHeapProps(D3D12_HEAP_TYPE_READBACK);
            auto rdCompRb = makeBufferDesc(256u);
            HRESULT hrScratch = S_OK;
            auto tryAllocScratch = [&]() -> bool {
                sharedScratch.Reset();
                compactInfoBuf.Reset();
                compactInfoRb.Reset();
                hrScratch = device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdScratch, D3D12_RESOURCE_STATE_COMMON, nullptr, IID_PPV_ARGS(&sharedScratch));
                if (FAILED(hrScratch)) return false;
                hrScratch = device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdCompInfo, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, nullptr, IID_PPV_ARGS(&compactInfoBuf));
                if (FAILED(hrScratch)) return false;
                hrScratch = device->CreateCommittedResource(&hpRb, D3D12_HEAP_FLAG_NONE, &rdCompRb, D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&compactInfoRb));
                return SUCCEEDED(hrScratch);
            };
            if (!tryAllocScratch()) {
                // OOM recovery: release DLSS-G + RT slots (lazily recreated on next renderFrame) and retry once!
                dlssFg.releaseFeature();
                rtSlots[0].reset();
                rtSlots[1].reset();
                activeRtSlot = -1;
                if (!tryAllocScratch()) {
                    cmdList->Close();
                    HRESULT remHr = device->GetDeviceRemovedReason();
                    char ebuf[256];
                    std::snprintf(
                        ebuf, sizeof(ebuf),
                        "Failed allocating shared BLAS scratch buffer (hr=0x%08X removed=0x%08X scratch=%uMB)",
                        static_cast<unsigned>(hrScratch),
                        static_cast<unsigned>(remHr),
                        static_cast<unsigned>(rdScratch.Width / (1024ull * 1024ull))
                    );
                    err = ebuf;
                    return false;
                }
            }
        }

        // Suballocate small static BLASes. A separate committed resource for
        // every prop would waste up to 64 KiB per allocation.
        ComPtr<ID3D12Resource> staticPage;
        uint64_t pageUsed = 0, pageSize = 0;
        for (size_t si = 0; si < subGeoms.size(); ++si) {
            const auto& sg = subGeoms[si];
            const auto& bp = blasPlans[si];
            ComPtr<ID3D12Resource> blas;
            constexpr uint64_t align = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BYTE_ALIGNMENT;
            const uint64_t bytes = (std::max<uint64_t>(bp.info.ResultDataMaxSizeInBytes, align)+align-1) & ~(align-1);
            const bool pack = sg.objectId && !bp.tryCompact && bytes <= (512u << 10);
            uint64_t blasOffset = 0;
            auto rdBlas = makeBufferDesc(pack ? (4u << 20) : bytes, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
            HRESULT hrBlas = S_OK;
            if (pack && staticPage && pageUsed + bytes <= pageSize) {
                blas = staticPage;
                blasOffset = pageUsed;
                pageUsed += bytes;
            } else {
                hrBlas = device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdBlas, D3D12_RESOURCE_STATE_RAYTRACING_ACCELERATION_STRUCTURE, nullptr, IID_PPV_ARGS(&blas));
                if (pack && SUCCEEDED(hrBlas)) {
                    staticPage = blas;
                    pageUsed = bytes;
                    pageSize = rdBlas.Width;
                } else if (FAILED(hrBlas)) {
                    rdBlas.Width = bytes;
                }
            }
            if (FAILED(hrBlas)) {
                dlssFg.releaseFeature();
                rtSlots[0].reset();
                rtSlots[1].reset();
                activeRtSlot = -1;
                hrBlas = device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdBlas, D3D12_RESOURCE_STATE_RAYTRACING_ACCELERATION_STRUCTURE, nullptr, IID_PPV_ARGS(&blas));
            }
            if (FAILED(hrBlas)) {
                cmdList->Close();
                HRESULT remHr = device->GetDeviceRemovedReason();
                char ebuf[256];
                std::snprintf(
                    ebuf, sizeof(ebuf),
                    "Failed allocating BLAS buffer (subgeom=%zu hr=0x%08X removed=0x%08X size=%uMB)",
                    si,
                    static_cast<unsigned>(hrBlas),
                    static_cast<unsigned>(remHr),
                    static_cast<unsigned>(rdBlas.Width / (1024ull * 1024ull))
                );
                err = ebuf;
                return false;
            }

            D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_DESC buildDesc = {};
            if (sg.maxVert >= kHighStart) {
                void* mapped = nullptr;
                D3D12_RANGE noRead{0,0};
                if (FAILED(buildCorners->Map(0, &noRead, &mapped))) {
                    cmdList->Close();
                    err = "Failed mapping RTX split geometry staging";
                    return false;
                }
                auto* dst = static_cast<float*>(mapped);
                for (uint32_t j=0; j<sg.indexCount; ++j) {
                    const uint32_t local = sg.sourceIndices[j];
                    if (local >= sg.source->sourceVertices().size()) {
                        buildCorners->Unmap(0, nullptr);
                        cmdList->Close();
                        err = "Out-of-range RTX triangle index";
                        return false;
                    }
                    std::memcpy(dst + size_t(j)*3, sg.source->sourceVertices()[local].pos, 12);
                }
                D3D12_RANGE written{0, size_t(sg.indexCount)*12};
                buildCorners->Unmap(0, &written);
            }
            buildDesc.Inputs = bp.inputs;
            buildDesc.ScratchAccelerationStructureData = sharedScratch->GetGPUVirtualAddress();
            buildDesc.DestAccelerationStructureData = blas->GetGPUVirtualAddress() + blasOffset;

            if (bp.tryCompact) {
                D3D12_RAYTRACING_ACCELERATION_STRUCTURE_POSTBUILD_INFO_DESC postDesc = {};
                postDesc.DestBuffer = compactInfoBuf->GetGPUVirtualAddress();
                postDesc.InfoType = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_POSTBUILD_INFO_COMPACTED_SIZE;
                cmdList->BuildRaytracingAccelerationStructure(&buildDesc, 1, &postDesc);
                D3D12_RESOURCE_BARRIER bars[2] = {
                    makeUavBarrier(blas.Get()),
                    makeTransition(compactInfoBuf.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE)
                };
                cmdList->ResourceBarrier(2, bars);
                cmdList->CopyBufferRegion(compactInfoRb.Get(), 0, compactInfoBuf.Get(), 0, sizeof(uint64_t));
                auto bBack = makeTransition(compactInfoBuf.Get(), D3D12_RESOURCE_STATE_COPY_SOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
                cmdList->ResourceBarrier(1, &bBack);
                cmdList->Close();
                ID3D12CommandList* bLists[] = { cmdList.Get() };
                queue->ExecuteCommandLists(1, bLists);
                waitGpu();

                uint64_t compBytes = 0ull;
                {
                    void* pInfo = nullptr;
                    D3D12_RANGE rdR = { 0, sizeof(uint64_t) };
                    if (SUCCEEDED(compactInfoRb->Map(0, &rdR, &pInfo)) && pInfo) {
                        std::memcpy(&compBytes, pInfo, sizeof(uint64_t));
                        D3D12_RANGE wrR = { 0, 0 };
                        compactInfoRb->Unmap(0, &wrR);
                    }
                }
                cmdAlloc->Reset();
                cmdList->Reset(cmdAlloc.Get(), nullptr);

                if (compBytes >= 256ull && compBytes < (bp.info.ResultDataMaxSizeInBytes * 9ull) / 10ull) {
                    ComPtr<ID3D12Resource> compactBlas;
                    auto rdComp = makeBufferDesc(compBytes, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
                    if (SUCCEEDED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdComp, D3D12_RESOURCE_STATE_RAYTRACING_ACCELERATION_STRUCTURE, nullptr, IID_PPV_ARGS(&compactBlas)))) {
                        cmdList->CopyRaytracingAccelerationStructure(
                            compactBlas->GetGPUVirtualAddress(),
                            blas->GetGPUVirtualAddress(),
                            D3D12_RAYTRACING_ACCELERATION_STRUCTURE_COPY_MODE_COMPACT);
                        auto cBar = makeUavBarrier(compactBlas.Get());
                        cmdList->ResourceBarrier(1, &cBar);
                        cmdList->Close();
                        ID3D12CommandList* cLists[] = { cmdList.Get() };
                        queue->ExecuteCommandLists(1, cLists);
                        waitGpu();
                        blas = compactBlas; // Drops uncompacted BLAS immediately!
                        cmdAlloc->Reset();
                        cmdList->Reset(cmdAlloc.Get(), nullptr);
                    }
                }
            } else {
                cmdList->BuildRaytracingAccelerationStructure(&buildDesc, 0, nullptr);
                D3D12_RESOURCE_BARRIER uavBars[2] = {
                    makeUavBarrier(blas.Get()),
                    makeUavBarrier(sharedScratch.Get())
                };
                cmdList->ResourceBarrier(2, uavBars);
                // Compacted parts already wait for the post-build size query.
                if (sg.maxVert >= kHighStart) flushChunk(true);
            }

            if (sg.instMeshIdx >= 0) {
                InstMeshPart part;
                part.blasGpuVA = blas->GetGPUVirtualAddress();
                part.firstTri = sg.firstTri;
                part.opaque = sg.opaque;
                instMeshParts[static_cast<size_t>(sg.instMeshIdx)].push_back(part);
                blasList.push_back(blas);
            } else {
                D3D12_RAYTRACING_INSTANCE_DESC inst = {};
                inst.Transform[0][0] = 1.0f;
                inst.Transform[1][1] = 1.0f;
                inst.Transform[2][2] = 1.0f;
                inst.InstanceID = 0; // Populated with sequential slot index in stageTlasInstances()!
                inst.InstanceMask = sg.instanceMask;
                inst.InstanceContributionToHitGroupIndex = 0;
                inst.Flags = D3D12_RAYTRACING_INSTANCE_FLAG_TRIANGLE_CULL_DISABLE;
                inst.AccelerationStructure = blas->GetGPUVirtualAddress() + blasOffset;
                if (sg.isDynamic) {
                    dynTlasInstances.push_back(inst);
                    dynTlasFirstTri.push_back(sg.firstTri);
                    DynBlasRecord rec;
                    rec.blas = blas;
                    rec.firstIndex = sg.firstIndex;
                    rec.indexCount = sg.indexCount;
                    rec.blasVertexCount = std::max(overlayVertStart, 1u);
                    rec.minVert = sg.minVert;
                    rec.maxVert = sg.maxVert;
                    rec.opaque = sg.opaque;
                    dynBlasRecords.push_back(rec);
                } else {
                    const uint32_t stSlot = static_cast<uint32_t>(staticTlasInstances.size());
                    staticTlasInstances.push_back(inst);
                    staticTlasFirstTri.push_back(sg.firstTri);
                    DynBlasRecord rec;
                    rec.blas = blas;
                    rec.firstIndex = sg.firstIndex;
                    rec.indexCount = sg.indexCount;
                    rec.blasVertexCount = std::max(dynVertStart, 1u);
                    rec.minVert = sg.minVert;
                    rec.maxVert = sg.maxVert;
                    rec.tlasSlotIdx = stSlot;
                    rec.objectId = sg.objectId;
                    rec.byteOffset = blasOffset;
                    rec.opaque = sg.opaque;
                    rec.updatable = allowStaticUpdate;
                    staticBlasRecords.push_back(rec);
                }
            }
        }
        // Flush any batched non-compacted BLAS builds and immediately release shared scratch!
        cmdList->Close();
        {
            ID3D12CommandList* fLists[] = { cmdList.Get() };
            queue->ExecuteCommandLists(1, fLists);
            waitGpu();
        }
        buildCorners.Reset();
        sharedScratch.Reset();
        compactInfoBuf.Reset();
        compactInfoRb.Reset();

        cmdAlloc->Reset();
        cmdList->Reset(cmdAlloc.Get(), nullptr);

        if (allowStaticUpdate && !staticBlasRecords.empty() && maxStaticUpdateScratch > 0) {
            auto rdStRefit = makeBufferDesc(std::max<uint64_t>(maxStaticUpdateScratch, 256u), D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
            if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdStRefit, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, nullptr, IID_PPV_ARGS(&staticBlasScratch)))) {
                for (auto& r : staticBlasRecords) r.updatable = false; // Fall back to single-chunk rebuild if tight on VRAM
            }
        }

        baseTlasInstances = staticTlasInstances;
        baseTlasInstances.insert(baseTlasInstances.end(), dynTlasInstances.begin(), dynTlasInstances.end());
        baseTlasFirstTri = staticTlasFirstTri;
        baseTlasFirstTri.insert(baseTlasFirstTri.end(), dynTlasFirstTri.begin(), dynTlasFirstTri.end());

        // Expand base scene instances + hardware DXR 1.1 Proxy / MASH instances
        std::vector<D3D12_RAYTRACING_INSTANCE_DESC> instances = baseTlasInstances;
        std::vector<uint32_t> instanceFirstTris = baseTlasFirstTri;
        instances.reserve(baseTlasInstances.size() + scene.instances.size() * 2u);
        instanceFirstTris.reserve(baseTlasFirstTri.size() + scene.instances.size() * 2u);
        preparePickOwners(instances.size(), scene.instances);
        for (const auto& idesc : scene.instances) {
            if (idesc.meshIdx >= instMeshParts.size()) continue;
            for (const auto& part : instMeshParts[idesc.meshIdx]) {
                D3D12_RAYTRACING_INSTANCE_DESC inst = {};
                std::memcpy(&inst.Transform[0][0], idesc.transform, sizeof(float) * 12u);
                inst.InstanceID = 0;
                inst.InstanceMask = idesc.instanceMask;
                inst.InstanceContributionToHitGroupIndex = (idesc.overrideMatIdx >= 0) ? static_cast<UINT>(idesc.overrideMatIdx + 1) : 0u;
                inst.Flags = D3D12_RAYTRACING_INSTANCE_FLAG_TRIANGLE_CULL_DISABLE;
                inst.AccelerationStructure = part.blasGpuVA;
                instances.push_back(inst);
                instanceFirstTris.push_back(part.firstTri);
            }
        }
        if (instances.empty()) {
            cmdList->Close();
            err = "No active TLAS instances";
            return false;
        }

        // Allocate persistent dynamic staging & refit scratch buffers (zero allocations during deformation!)
        {
            dynVbStagingCap = dynVertCap;
            if (!createUploadBuffer(nullptr, static_cast<size_t>(dynVbStagingCap) * sizeof(RtxVertex), dynVbStaging)) {
                cmdList->Close();
                err = "Failed allocating dynamic VB staging buffer";
                return false;
            }
            D3D12_RANGE zRange = { 0, 0 };
            if (FAILED(dynVbStaging->Map(0, &zRange, reinterpret_cast<void**>(&dynVbStagingPtr))) || !dynVbStagingPtr) {
                cmdList->Close();
                err = "Failed mapping dynamic VB staging buffer";
                return false;
            }
            dynBlasScratchCap = std::max<uint64_t>(maxDynUpdateScratch, 4ull * 1024ull * 1024ull);
            auto rdRefit = makeBufferDesc(dynBlasScratchCap, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
            if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdRefit, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, nullptr, IID_PPV_ARGS(&dynBlasScratch)))) {
                cmdList->Close();
                err = "Failed allocating dynamic BLAS refit scratch";
                return false;
            }
        }

        // Build TLAS + 32-bit per-instance triangle offset table
        if (!stageTlasInstances(instances, instanceFirstTris, false)) {
            cmdList->Close();
            err = "Failed uploading TLAS instance descs";
            return false;
        }

        D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_INPUTS tlasIn = {};
        tlasIn.Type = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_TYPE_TOP_LEVEL;
        tlasIn.Flags = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_ALLOW_UPDATE
                     | D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PREFER_FAST_TRACE;
        tlasIn.NumDescs = tlasInstanceCount;
        tlasIn.DescsLayout = D3D12_ELEMENTS_LAYOUT_ARRAY;
        tlasIn.InstanceDescs = tlasInstUpload->GetGPUVirtualAddress();

        D3D12_RAYTRACING_ACCELERATION_STRUCTURE_PREBUILD_INFO tlasInfo = {};
        device->GetRaytracingAccelerationStructurePrebuildInfo(&tlasIn, &tlasInfo);

        tlasScratchCapacity = std::max<uint64_t>(std::max(tlasInfo.ScratchDataSizeInBytes, tlasInfo.UpdateScratchDataSizeInBytes), 4096u);
        tlasBufCapacity = std::max<uint64_t>(tlasInfo.ResultDataMaxSizeInBytes, 4096u);
        auto rdTS = makeBufferDesc(tlasScratchCapacity, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
        auto rdTR = makeBufferDesc(tlasBufCapacity, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
        if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdTS, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, nullptr, IID_PPV_ARGS(&tlasScratch))) ||
            FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdTR, D3D12_RESOURCE_STATE_RAYTRACING_ACCELERATION_STRUCTURE, nullptr, IID_PPV_ARGS(&tlasBuf)))) {
            cmdList->Close();
            err = "Failed allocating TLAS buffers";
            return false;
        }

        D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_DESC tlasBuild = {};
        tlasBuild.Inputs = tlasIn;
        tlasBuild.ScratchAccelerationStructureData = tlasScratch->GetGPUVirtualAddress();
        tlasBuild.DestAccelerationStructureData = tlasBuf->GetGPUVirtualAddress();
        cmdList->BuildRaytracingAccelerationStructure(&tlasBuild, 0, nullptr);
        auto tlasBar = makeUavBarrier(tlasBuf.Get());
        cmdList->ResourceBarrier(1, &tlasBar);
        tlasSupportsRefit = true;
        tlasRefitCount = 0u;
        pendingInstTlas = false;

        cmdList->Close();
        ID3D12CommandList* lists[] = { cmdList.Get() };
        queue->ExecuteCommandLists(1, lists);
        waitGpu();

        // Write scene SRVs
        D3D12_SHADER_RESOURCE_VIEW_DESC tlasSrv = {};
        tlasSrv.ViewDimension = D3D12_SRV_DIMENSION_RAYTRACING_ACCELERATION_STRUCTURE;
        tlasSrv.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
        tlasSrv.RaytracingAccelerationStructure.Location = tlasBuf->GetGPUVirtualAddress();
        device->CreateShaderResourceView(nullptr, &tlasSrv, cpuHandle(kDescTlas));

        writeVertexPages();
        if (FAILED(device->GetDeviceRemovedReason())) {
            err = "DX12 device error creating RTX vertex views";
            return false;
        }
        writeBufferSrv(kDescIndices, ibBuf.Get(), ibCapIndices, sizeof(uint32_t));
        writeBufferSrv(kDescTriMat, triMatBuf.Get(), tmCapTris, sizeof(uint32_t));
        writeBufferSrv(kDescMaterials, matBuf.Get(), matCapCount, sizeof(RtxMaterial));
        // Allocate optional previous-frame dynamic/overlay vertex buffer for exact per-vertex motion vectors
        prevDynVbBuf.Reset();
        prevDynVbCap = 0u;
        const uint32_t needPrevDynVerts = (vbCapVerts > dynVertStart) ? (vbCapVerts - dynVertStart) : 0u;
        if (needPrevDynVerts > 0u) {
            auto rdPrev = makeBufferDesc(std::max<uint64_t>(static_cast<uint64_t>(needPrevDynVerts) * sizeof(RtxVertex), 256u));
            if (SUCCEEDED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdPrev, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, nullptr, IID_PPV_ARGS(&prevDynVbBuf)))) {
                prevDynVbCap = needPrevDynVerts;
                writeBufferSrv(kDescPrevDynVertices, prevDynVbBuf.Get(), prevDynVbCap, sizeof(RtxVertex));
            } else if (dummyPrevVertBuf) {
                writeBufferSrv(kDescPrevDynVertices, dummyPrevVertBuf.Get(), 1u, sizeof(RtxVertex));
            }
        } else if (dummyPrevVertBuf) {
            writeBufferSrv(kDescPrevDynVertices, dummyPrevVertBuf.Get(), 1u, sizeof(RtxVertex));
        }

        err.clear();
        hasScene = true;
        pendingMatUpload = false;
        pendingDynRefit = false; pendingDynUvOnly = false; pendingDynStart = pendingDynCount = 0;
        pendingInstTlas = false;
        pendingOvRefit = false; pendingOvUvOnly = false; pendingOvStart = pendingOvCount = 0;
        pendingStaticUvPatches.clear();
        overlayVertCount = 0;
        ovStagingSeeded = false;
        overlayBlasRecords.clear();
        hasAnyNonOpaqueOrTrans = false;
        hasAnyVolumeMesh = false;
        hasMappedVolume = false;
        for (const auto& m : mats) {
            if ((m.flags & 128u) != 0u) {
                hasAnyVolumeMesh = true;
                hasMappedVolume |= m.transProjLayer >= 0;
                hasAnyNonOpaqueOrTrans = true;
            } else if (m.opacity < 0.995f || m.opacityTexIdx >= 0 || m.transmission > 0.02f) {
                hasAnyNonOpaqueOrTrans = true;
            }
        }
        sampleIdx = 0;
        oidnAuxDirty = true;
        nextCpuOidnTarget = 16u;
        dlssResetPending = true;
        return true;
    }

    bool anyTextureDirty(const std::vector<RtxTextureUpload>& textures) const {
        const uint32_t numTex = static_cast<uint32_t>(std::min<size_t>(textures.size(), kMaxBindlessTextures));
        if (matTextures.size() != numTex) return true;
        for (uint32_t i = 0; i < numTex; ++i) {
            const auto& tu = textures[i];
            if (tu.revision == 0ull || matTexRevs[i] != tu.revision || !matTextures[i]) {
                const bool hasHalf = tu.isFloat && (tu.rgba16f != nullptr);
                const void* src = hasHalf ? static_cast<const void*>(tu.rgba16f)
                                : (tu.isFloat ? static_cast<const void*>(tu.rgba32f) : static_cast<const void*>(tu.rgba8));
                if (tu.width > 0 && tu.height > 0 && src) return true;
                if (matTextures[i]) return true;
            }
        }
        return false;
    }

    // Zero-stall (<0.02ms) material/texture-only GPU update:
    // - Scalar-only changes: memcpy into persistent staging buffer & fuse CopyBufferRegion into renderFrame() (ZERO waitGpu!)
    // - Texture changes: upload only dirty textures cleanly
    bool updateMaterials(const std::vector<RtxMaterial>& materials, const std::vector<RtxTextureUpload>& textures) {
        if (!available || !hasScene || !matBuf) return false;
        if (materials.empty() || materials.size() > matCapCount) return false;

        hasAnyNonOpaqueOrTrans = false;
        hasAnyVolumeMesh = false;
        hasMappedVolume = false;
        for (const auto& m : materials) {
            if ((m.flags & 128u) != 0u) {
                hasAnyVolumeMesh = true;
                hasMappedVolume |= m.transProjLayer >= 0;
                hasAnyNonOpaqueOrTrans = true;
            } else if (m.opacity < 0.995f || m.opacityTexIdx >= 0 || m.transmission > 0.02f) {
                hasAnyNonOpaqueOrTrans = true;
            }
        }

        const uint32_t matCount = static_cast<uint32_t>(materials.size());
        const size_t matBytes = static_cast<size_t>(matCount) * sizeof(RtxMaterial);
        if (!anyTextureDirty(textures)) {
            if (matCount > matStagingCap || !matStagingBuf || !matStagingPtr) {
                if (matStagingBuf && matStagingPtr) { matStagingBuf->Unmap(0, nullptr); matStagingPtr = nullptr; }
                matStagingBuf.Reset();
                matStagingCap = std::max<uint32_t>(matCapCount, matCount);
                if (!createUploadBuffer(nullptr, static_cast<size_t>(matStagingCap) * sizeof(RtxMaterial), matStagingBuf)) {
                    return false;
                }
                D3D12_RANGE z = { 0, 0 };
                if (FAILED(matStagingBuf->Map(0, &z, reinterpret_cast<void**>(&matStagingPtr)))) {
                    matStagingBuf.Reset();
                    matStagingPtr = nullptr;
                    return false;
                }
            }
            std::memcpy(matStagingPtr, materials.data(), matBytes);
            pendingMatUpload = true;
            pendingMatCount = matCount;
            sampleIdx = 0;
            oidnAuxDirty = true;
            nextCpuOidnTarget = 16u;
            rtSlots[0].oslValid = false;
            rtSlots[1].oslValid = false;
            return true;
        }

        waitGpu();
        cmdAlloc->Reset();
        cmdList->Reset(cmdAlloc.Get(), nullptr);
        std::vector<ComPtr<ID3D12Resource>> keepAlive;
        if (pendingDynRefit) {
            recordPendingDynRefit(cmdList.Get(), true);
        }
        if (pendingOvRefit) {
            recordPendingOvRefit(cmdList.Get(), true);
        }
        if (matCount > matStagingCap || !matStagingBuf || !matStagingPtr) {
            if (matStagingBuf && matStagingPtr) { matStagingBuf->Unmap(0, nullptr); matStagingPtr = nullptr; }
            matStagingBuf.Reset();
            matStagingCap = std::max<uint32_t>(matCapCount, matCount);
            if (!createUploadBuffer(nullptr, static_cast<size_t>(matStagingCap) * sizeof(RtxMaterial), matStagingBuf)) {
                cmdList->Close();
                return false;
            }
            D3D12_RANGE z = { 0, 0 };
            matStagingBuf->Map(0, &z, reinterpret_cast<void**>(&matStagingPtr));
        }
        std::memcpy(matStagingPtr, materials.data(), matBytes);
        pendingMatUpload = false;
        auto bToCopy = makeTransition(matBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST);
        cmdList->ResourceBarrier(1, &bToCopy);
        cmdList->CopyBufferRegion(matBuf.Get(), 0, matStagingBuf.Get(), 0, matBytes);
        auto bToSrv = makeTransition(matBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        cmdList->ResourceBarrier(1, &bToSrv);

        uploadDirtyTextures(textures, keepAlive);

        cmdList->Close();
        ID3D12CommandList* lists[] = { cmdList.Get() };
        queue->ExecuteCommandLists(1, lists);
        waitGpu();

        sampleIdx = 0;
        oidnAuxDirty = true;
        nextCpuOidnTarget = 16u;
        rtSlots[0].oslValid = false;
        rtSlots[1].oslValid = false;
        return true;
    }

    // Dynamically grow ONLY the overlay tail of vbBuf/ibBuf/triMatBuf on GPU (~0.2ms CopyBufferRegion)
    // while keeping [0..overlayVertStart) static + dynamic offsets and DXR 1.1 BLASes 100% intact!
    bool growOverlayBuffers(
        uint32_t ovVertsNeed,
        uint32_t ovIndicesNeed,
        uint32_t ovTrisNeed,
        std::vector<ComPtr<ID3D12Resource>>& keepAlive
    ) {
        const uint64_t needVb = static_cast<uint64_t>(overlayVertStart) + ovVertsNeed;
        const uint64_t needIb = static_cast<uint64_t>(overlayIdxStart) + ovIndicesNeed;
        const uint64_t needTm = static_cast<uint64_t>(overlayTriStart) + ovTrisNeed;
        const bool growVb = (needVb > vbCapVerts);
        const bool growIb = (needIb > ibCapIndices);
        const bool growTm = (needTm > tmCapTris);
        if (!growVb && !growIb && !growTm) return true;

        constexpr uint64_t kMaxBufBytes = 2147483648ull - 4096ull;
        const uint64_t maxVbElems = std::min<uint64_t>(kHighStart, uint64_t(dynVertStart) + kVertexPageSize);
        const uint64_t maxIbElems = kMaxBufBytes / sizeof(uint32_t);
        const uint64_t maxTmElems = kMaxBufBytes / sizeof(uint32_t);

        uint64_t nextVbCap = vbCapVerts;
        if (growVb) {
            uint64_t ovTail = std::max<uint64_t>(static_cast<uint64_t>(ovVertsNeed) * 2ull, static_cast<uint64_t>(ovVertsNeed) + 131072ull);
            nextVbCap = std::min<uint64_t>(static_cast<uint64_t>(overlayVertStart) + ovTail, maxVbElems);
            if (nextVbCap < needVb) return false;
        }
        uint64_t nextIbCap = ibCapIndices;
        if (growIb) {
            uint64_t ovTail = std::max<uint64_t>(static_cast<uint64_t>(ovIndicesNeed) * 2ull, static_cast<uint64_t>(ovIndicesNeed) + 393216ull);
            nextIbCap = std::min<uint64_t>(static_cast<uint64_t>(overlayIdxStart) + ovTail, maxIbElems);
            if (nextIbCap < needIb) return false;
        }
        uint64_t nextTmCap = tmCapTris;
        if (growTm) {
            uint64_t ovTail = std::max<uint64_t>(static_cast<uint64_t>(ovTrisNeed) * 2ull, static_cast<uint64_t>(ovTrisNeed) + 131072ull);
            nextTmCap = std::min<uint64_t>(static_cast<uint64_t>(overlayTriStart) + ovTail, maxTmElems);
            if (nextTmCap < needTm) return false;
        }

        auto hpDef = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
        ComPtr<ID3D12Resource> newVb, newIb, newTm;
        if (growVb) {
            auto rd = makeBufferDesc(std::max<uint64_t>(nextVbCap * sizeof(RtxVertex), 256u));
            if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rd, D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&newVb)))) {
                return false;
            }
        }
        if (growIb) {
            auto rd = makeBufferDesc(std::max<uint64_t>(nextIbCap * sizeof(uint32_t), 256u));
            if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rd, D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&newIb)))) {
                return false;
            }
        }
        if (growTm) {
            auto rd = makeBufferDesc(std::max<uint64_t>(nextTmCap * sizeof(uint32_t), 256u));
            if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rd, D3D12_RESOURCE_STATE_COPY_DEST, nullptr, IID_PPV_ARGS(&newTm)))) {
                return false;
            }
        }

        D3D12_RESOURCE_BARRIER oldToSrc[3];
        UINT nOld = 0;
        if (growVb && overlayVertStart > 0u) oldToSrc[nOld++] = makeTransition(vbBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_SOURCE);
        if (growIb && overlayIdxStart > 0u)  oldToSrc[nOld++] = makeTransition(ibBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_SOURCE);
        if (growTm && overlayTriStart > 0u)  oldToSrc[nOld++] = makeTransition(triMatBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_SOURCE);
        if (nOld > 0) cmdList->ResourceBarrier(nOld, oldToSrc);

        if (growVb && overlayVertStart > 0u) {
            cmdList->CopyBufferRegion(newVb.Get(), 0, vbBuf.Get(), 0, static_cast<uint64_t>(overlayVertStart) * sizeof(RtxVertex));
        }
        if (growIb && overlayIdxStart > 0u) {
            cmdList->CopyBufferRegion(newIb.Get(), 0, ibBuf.Get(), 0, static_cast<uint64_t>(overlayIdxStart) * sizeof(uint32_t));
        }
        if (growTm && overlayTriStart > 0u) {
            cmdList->CopyBufferRegion(newTm.Get(), 0, triMatBuf.Get(), 0, static_cast<uint64_t>(overlayTriStart) * sizeof(uint32_t));
        }

        D3D12_RESOURCE_BARRIER newToSrv[3];
        UINT nNew = 0;
        if (growVb) newToSrv[nNew++] = makeTransition(newVb.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        if (growIb) newToSrv[nNew++] = makeTransition(newIb.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        if (growTm) newToSrv[nNew++] = makeTransition(newTm.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        if (nNew > 0) cmdList->ResourceBarrier(nNew, newToSrv);

        if (growVb) {
            keepAlive.push_back(vbBuf);
            vbBuf = newVb;
            vbCapVerts = static_cast<uint32_t>(nextVbCap);
            writeVertexPages();
            const uint32_t needPrev = (vbCapVerts > dynVertStart) ? (vbCapVerts - dynVertStart) : 0u;
            if (needPrev > prevDynVbCap) {
                ComPtr<ID3D12Resource> newPrev;
                auto rdPrev = makeBufferDesc(std::max<uint64_t>(static_cast<uint64_t>(needPrev) * sizeof(RtxVertex), 256u));
                if (SUCCEEDED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdPrev, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, nullptr, IID_PPV_ARGS(&newPrev)))) {
                    if (prevDynVbBuf) keepAlive.push_back(prevDynVbBuf);
                    prevDynVbBuf = newPrev;
                    prevDynVbCap = needPrev;
                    writeBufferSrv(kDescPrevDynVertices, prevDynVbBuf.Get(), prevDynVbCap, sizeof(RtxVertex));
                } else {
                    if (prevDynVbBuf) keepAlive.push_back(prevDynVbBuf);
                    prevDynVbBuf.Reset();
                    prevDynVbCap = 0u;
                    if (dummyPrevVertBuf) writeBufferSrv(kDescPrevDynVertices, dummyPrevVertBuf.Get(), 1u, sizeof(RtxVertex));
                }
                ovLayoutRendered = false;
            }
        }
        if (growIb) {
            keepAlive.push_back(ibBuf);
            ibBuf = newIb;
            ibCapIndices = static_cast<uint32_t>(nextIbCap);
            writeBufferSrv(kDescIndices, ibBuf.Get(), ibCapIndices, sizeof(uint32_t));
        }
        if (growTm) {
            keepAlive.push_back(triMatBuf);
            triMatBuf = newTm;
            tmCapTris = static_cast<uint32_t>(nextTmCap);
            writeBufferSrv(kDescTriMat, triMatBuf.Get(), tmCapTris, sizeof(uint32_t));
        }
        return true;
    }

    // Persistent mapped UPLOAD staging for overlay VB / IB / TriMat (zero per-frame WDDM allocations during modeling!)
    bool ensureOverlayStaging(
        uint32_t needV,
        uint32_t needI,
        uint32_t needT,
        std::vector<ComPtr<ID3D12Resource>>& keepAlive
    ) {
        constexpr uint64_t kMaxBufBytes = 2147483648ull - 4096ull;
        const uint64_t maxVElems = kMaxBufBytes / sizeof(RtxVertex);
        const uint64_t maxIElems = kMaxBufBytes / sizeof(uint32_t);
        const uint64_t maxTElems = kMaxBufBytes / sizeof(uint32_t);

        if (needV > 0u && (needV > ovVbStagingCap || !ovVbStaging || !ovVbStagingPtr)) {
            if (ovVbStaging && ovVbStagingPtr) { ovVbStaging->Unmap(0, nullptr); ovVbStagingPtr = nullptr; }
            if (ovVbStaging) keepAlive.push_back(ovVbStaging);
            ovVbStaging.Reset();
            ovStagingSeeded = false;
            uint64_t nextCap = std::min<uint64_t>(std::max<uint64_t>(static_cast<uint64_t>(needV) * 2ull, 65536ull), maxVElems);
            if (nextCap < needV) { ovVbStagingCap = 0u; return false; }
            ovVbStagingCap = static_cast<uint32_t>(nextCap);
            if (!createUploadBuffer(nullptr, static_cast<size_t>(ovVbStagingCap) * sizeof(RtxVertex), ovVbStaging)) {
                ovVbStagingCap = 0u;
                return false;
            }
            D3D12_RANGE zOv = { 0, 0 };
            if (FAILED(ovVbStaging->Map(0, &zOv, reinterpret_cast<void**>(&ovVbStagingPtr))) || !ovVbStagingPtr) {
                ovVbStaging.Reset();
                ovVbStagingCap = 0u;
                return false;
            }
        }
        if (needI > 0u && (needI > ovIbStagingCap || !ovIbStaging || !ovIbStagingPtr)) {
            if (ovIbStaging && ovIbStagingPtr) { ovIbStaging->Unmap(0, nullptr); ovIbStagingPtr = nullptr; }
            if (ovIbStaging) keepAlive.push_back(ovIbStaging);
            ovIbStaging.Reset();
            uint64_t nextCap = std::min<uint64_t>(std::max<uint64_t>(static_cast<uint64_t>(needI) * 2ull, 196608ull), maxIElems);
            if (nextCap < needI) { ovIbStagingCap = 0u; return false; }
            ovIbStagingCap = static_cast<uint32_t>(nextCap);
            if (!createUploadBuffer(nullptr, static_cast<size_t>(ovIbStagingCap) * sizeof(uint32_t), ovIbStaging)) {
                ovIbStagingCap = 0u;
                return false;
            }
            D3D12_RANGE zOv = { 0, 0 };
            if (FAILED(ovIbStaging->Map(0, &zOv, reinterpret_cast<void**>(&ovIbStagingPtr))) || !ovIbStagingPtr) {
                ovIbStaging.Reset();
                ovIbStagingCap = 0u;
                return false;
            }
        }
        if (needT > 0u && (needT > ovTmStagingCap || !ovTmStaging || !ovTmStagingPtr)) {
            if (ovTmStaging && ovTmStagingPtr) { ovTmStaging->Unmap(0, nullptr); ovTmStagingPtr = nullptr; }
            if (ovTmStaging) keepAlive.push_back(ovTmStaging);
            ovTmStaging.Reset();
            uint64_t nextCap = std::min<uint64_t>(std::max<uint64_t>(static_cast<uint64_t>(needT) * 2ull, 65536ull), maxTElems);
            if (nextCap < needT) { ovTmStagingCap = 0u; return false; }
            ovTmStagingCap = static_cast<uint32_t>(nextCap);
            if (!createUploadBuffer(nullptr, static_cast<size_t>(ovTmStagingCap) * sizeof(uint32_t), ovTmStaging)) {
                ovTmStagingCap = 0u;
                return false;
            }
            D3D12_RANGE zOv = { 0, 0 };
            if (FAILED(ovTmStaging->Map(0, &zOv, reinterpret_cast<void**>(&ovTmStagingPtr))) || !ovTmStagingPtr) {
                ovTmStaging.Reset();
                ovTmStagingCap = 0u;
                return false;
            }
        }
        return true;
    }

    // Ultra-fast (~1-3ms) incremental overlay BLAS + optional base triMat patch + TLAS update
    bool updateOverlay(
        const RtxGeometryGroup& ovBoth,
        const RtxGeometryGroup& ovShadowOnly,
        const RtxGeometryGroup& ovPrimaryOnly,
        const std::vector<RtxMaterial>& materials,
        const std::vector<RtxTextureUpload>& textures,
        const std::vector<RtxTriMatPatch>& triMatPatches,
        const std::vector<RtxInstanceDesc>& liveInstances,
        bool isolatedOnly
    ) {
        // Split scenes rebuild geometry on topology edits. A refit of a gathered
        // position stream with global indices is not a valid DXR update.
        if (!available || !hasScene || vbHigh || !vbBuf || !ibBuf || !triMatBuf || !matBuf) return false;
        if (materials.empty() || materials.size() > matCapCount) return false;

        struct OvSub {
            uint32_t firstIndex;
            uint32_t indexCount;
            uint32_t firstTri;
            uint8_t instanceMask;
            bool opaque;
        };
        std::vector<RtxVertex> ovVerts;
        std::vector<uint32_t> ovIndices;
        std::vector<uint32_t> ovTriMats;
        std::vector<OvSub> ovSubs;

        auto appendOv = [&](const RtxGeometryGroup& g, uint8_t mask) {
            if (g.vertices.empty()) return;
            uint32_t vBase = overlayVertStart + static_cast<uint32_t>(ovVerts.size());
            ovVerts.insert(ovVerts.end(), g.vertices.begin(), g.vertices.end());
            auto addPart = [&](const std::vector<uint32_t>& idx, const std::vector<uint32_t>& tm, bool opaque) {
                if (idx.empty() || tm.empty()) return;
                OvSub sg;
                sg.firstIndex = overlayIdxStart + static_cast<uint32_t>(ovIndices.size());
                sg.indexCount = static_cast<uint32_t>(idx.size());
                sg.firstTri = overlayTriStart + static_cast<uint32_t>(ovTriMats.size());
                sg.instanceMask = mask;
                sg.opaque = opaque;
                ovSubs.push_back(sg);
                ovIndices.reserve(ovIndices.size() + idx.size());
                for (uint32_t i : idx) ovIndices.push_back(i + vBase);
                ovTriMats.insert(ovTriMats.end(), tm.begin(), tm.end());
            };
            addPart(g.opaqueIndices, g.opaqueTriMats, true);
            addPart(g.nonOpaqueIndices, g.nonOpaqueTriMats, false);
        };
        appendOv(ovBoth, 0x07u);
        appendOv(ovShadowOnly, 0x06u);
        appendOv(ovPrimaryOnly, 0x05u);

        constexpr uint64_t kMaxBufBytes = 2147483648ull - 4096ull;
        if (static_cast<uint64_t>(overlayVertStart) + ovVerts.size() > kMaxSceneVertices ||
            (static_cast<uint64_t>(overlayIdxStart) + ovIndices.size()) * sizeof(uint32_t) > kMaxBufBytes ||
            (static_cast<uint64_t>(overlayTriStart) + ovTriMats.size()) * sizeof(uint32_t) > kMaxBufBytes) {
            return false; // Exceeds 2GB D3D12 single-buffer limit -> caller falls back to uploadScene()
        }

        waitGpu();
        overlayBlasList.clear();
        overlayBlasRecords.clear();
        overlayTlasInstances.clear();
        overlayTlasFirstTri.clear();
        overlayVertCount = 0;
        ovStagingSeeded = false;
        pendingOvRefit = false;
        pendingOvUvOnly = false;
        pendingOvStart = pendingOvCount = 0;

        cmdAlloc->Reset();
        cmdList->Reset(cmdAlloc.Get(), nullptr);
        std::vector<ComPtr<ID3D12Resource>> keepAlive;
        const bool needGrowOv = (overlayVertStart + ovVerts.size() > vbCapVerts) ||
                                (overlayIdxStart + ovIndices.size() > ibCapIndices) ||
                                (overlayTriStart + ovTriMats.size() > tmCapTris);
        if (needGrowOv) {
            if (!growOverlayBuffers(
                    static_cast<uint32_t>(ovVerts.size()),
                    static_cast<uint32_t>(ovIndices.size()),
                    static_cast<uint32_t>(ovTriMats.size()),
                    keepAlive)) {
                cmdList->Close();
                return false;
            }
        }
        auto failAfterGrow = [&]() -> bool {
            cmdList->Close();
            if (needGrowOv) hasScene = false;
            return false;
        };
        if (pendingDynRefit) {
            recordPendingDynRefit(cmdList.Get(), false);
        }

        // 1. Upload materials (reuse persistent matStagingBuf -> zero Upload-heap alloc!)
        {
            const uint32_t matCount = static_cast<uint32_t>(materials.size());
            const size_t matBytes = static_cast<size_t>(matCount) * sizeof(RtxMaterial);
            if (matCount > matStagingCap || !matStagingBuf || !matStagingPtr) {
                if (matStagingBuf && matStagingPtr) { matStagingBuf->Unmap(0, nullptr); matStagingPtr = nullptr; }
                if (matStagingBuf) keepAlive.push_back(matStagingBuf);
                matStagingBuf.Reset();
                matStagingCap = std::max<uint32_t>(matCapCount, matCount);
                if (!createUploadBuffer(nullptr, static_cast<size_t>(matStagingCap) * sizeof(RtxMaterial), matStagingBuf)) {
                    return failAfterGrow();
                }
                D3D12_RANGE zMat = { 0, 0 };
                matStagingBuf->Map(0, &zMat, reinterpret_cast<void**>(&matStagingPtr));
            }
            std::memcpy(matStagingPtr, materials.data(), matBytes);
            pendingMatUpload = false;
            auto b1 = makeTransition(matBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST);
            cmdList->ResourceBarrier(1, &b1);
            cmdList->CopyBufferRegion(matBuf.Get(), 0, matStagingBuf.Get(), 0, matBytes);
            auto b2 = makeTransition(matBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
            cmdList->ResourceBarrier(1, &b2);
        }

        // 2. Patch base triMat slices if any existing static mesh changed shader (same opacity class)
        if (!triMatPatches.empty()) {
            size_t totalPatchTris = 0;
            for (const auto& p : triMatPatches) totalPatchTris += p.triMats.size();
            if (totalPatchTris > 0) {
                std::vector<uint32_t> flat;
                flat.reserve(totalPatchTris);
                for (const auto& p : triMatPatches) flat.insert(flat.end(), p.triMats.begin(), p.triMats.end());
                ComPtr<ID3D12Resource> stPatch;
                if (!createUploadBuffer(flat.data(), flat.size() * sizeof(uint32_t), stPatch)) { return failAfterGrow(); }
                keepAlive.push_back(stPatch);
                auto b1 = makeTransition(triMatBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST);
                cmdList->ResourceBarrier(1, &b1);
                size_t srcOff = 0;
                for (const auto& p : triMatPatches) {
                    if (p.triMats.empty()) continue;
                    if (p.firstTri + p.triMats.size() <= overlayTriStart) {
                        cmdList->CopyBufferRegion(
                            triMatBuf.Get(), static_cast<uint64_t>(p.firstTri) * sizeof(uint32_t),
                            stPatch.Get(), static_cast<uint64_t>(srcOff) * sizeof(uint32_t),
                            static_cast<uint64_t>(p.triMats.size()) * sizeof(uint32_t));
                    }
                    srcOff += p.triMats.size();
                }
                auto b2 = makeTransition(triMatBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
                cmdList->ResourceBarrier(1, &b2);
            }
        }

        // 3. Upload overlay vertices / indices / triMats into tail headroom via persistent staging
        if (!ovVerts.empty() && !ovIndices.empty()) {
            if (!ensureOverlayStaging(
                    static_cast<uint32_t>(ovVerts.size()),
                    static_cast<uint32_t>(ovIndices.size()),
                    static_cast<uint32_t>(ovTriMats.size()),
                    keepAlive)) {
                return failAfterGrow();
            }
            std::memcpy(ovVbStagingPtr, ovVerts.data(), ovVerts.size() * sizeof(RtxVertex));
            std::memcpy(ovIbStagingPtr, ovIndices.data(), ovIndices.size() * sizeof(uint32_t));
            std::memcpy(ovTmStagingPtr, ovTriMats.data(), ovTriMats.size() * sizeof(uint32_t));
            D3D12_RESOURCE_BARRIER toCopy[3] = {
                makeTransition(vbBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST),
                makeTransition(ibBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST),
                makeTransition(triMatBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST)
            };
            cmdList->ResourceBarrier(3, toCopy);
            copyVertexRange(cmdList.Get(), vbBuf.Get(), vbHigh.Get(), static_cast<uint64_t>(overlayVertStart) * sizeof(RtxVertex), ovVbStaging.Get(), 0, ovVerts.size() * sizeof(RtxVertex));
            cmdList->CopyBufferRegion(ibBuf.Get(), static_cast<uint64_t>(overlayIdxStart) * sizeof(uint32_t), ovIbStaging.Get(), 0, ovIndices.size() * sizeof(uint32_t));
            cmdList->CopyBufferRegion(triMatBuf.Get(), static_cast<uint64_t>(overlayTriStart) * sizeof(uint32_t), ovTmStaging.Get(), 0, ovTriMats.size() * sizeof(uint32_t));
            D3D12_RESOURCE_BARRIER toSrv[3] = {
                makeTransition(vbBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
                makeTransition(ibBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
                makeTransition(triMatBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE)
            };
            cmdList->ResourceBarrier(3, toSrv);
        }

        // 4. Upload any new/dirty textures
        uploadDirtyTextures(textures, keepAlive);

        // 5. Build tiny BLAS(es) for overlay geometry only (reusing persistent ovBlasScratch)
        auto hpDef = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
        for (const auto& sg : ovSubs) {
            D3D12_RAYTRACING_GEOMETRY_DESC gd = {};
            gd.Type = D3D12_RAYTRACING_GEOMETRY_TYPE_TRIANGLES;
            gd.Flags = sg.opaque ? D3D12_RAYTRACING_GEOMETRY_FLAG_OPAQUE : D3D12_RAYTRACING_GEOMETRY_FLAG_NONE;
            gd.Triangles.VertexBuffer.StartAddress = vbBuf->GetGPUVirtualAddress();
            gd.Triangles.VertexBuffer.StrideInBytes = sizeof(RtxVertex);
            gd.Triangles.VertexCount = vbCapVerts;
            gd.Triangles.VertexFormat = DXGI_FORMAT_R32G32B32_FLOAT;
            gd.Triangles.IndexBuffer = ibBuf->GetGPUVirtualAddress() + static_cast<uint64_t>(sg.firstIndex) * sizeof(uint32_t);
            gd.Triangles.IndexCount = sg.indexCount;
            gd.Triangles.IndexFormat = DXGI_FORMAT_R32_UINT;

            D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_INPUTS inputs = {};
            inputs.Type = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_TYPE_BOTTOM_LEVEL;
            inputs.Flags = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PREFER_FAST_BUILD;
            inputs.NumDescs = 1;
            inputs.DescsLayout = D3D12_ELEMENTS_LAYOUT_ARRAY;
            inputs.pGeometryDescs = &gd;

            D3D12_RAYTRACING_ACCELERATION_STRUCTURE_PREBUILD_INFO info = {};
            device->GetRaytracingAccelerationStructurePrebuildInfo(&inputs, &info);
            uint64_t needOvScratch = std::max<uint64_t>(info.ScratchDataSizeInBytes, 256u);
            if (needOvScratch > ovBlasScratchCap || !ovBlasScratch) {
                ComPtr<ID3D12Resource> newScratch;
                uint64_t nextCap = std::max<uint64_t>(needOvScratch * 2u, 2ull * 1024ull * 1024ull);
                auto rdS = makeBufferDesc(nextCap, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
                if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdS, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, nullptr, IID_PPV_ARGS(&newScratch)))) {
                    return failAfterGrow();
                }
                if (ovBlasScratch) keepAlive.push_back(ovBlasScratch);
                ovBlasScratch = newScratch;
                ovBlasScratchCap = nextCap;
            }
            ComPtr<ID3D12Resource> blas;
            auto rdBlas = makeBufferDesc(std::max<uint64_t>(info.ResultDataMaxSizeInBytes, 256u), D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
            if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdBlas, D3D12_RESOURCE_STATE_RAYTRACING_ACCELERATION_STRUCTURE, nullptr, IID_PPV_ARGS(&blas)))) {
                return failAfterGrow();
            }
            D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_DESC buildDesc = {};
            buildDesc.Inputs = inputs;
            buildDesc.ScratchAccelerationStructureData = ovBlasScratch->GetGPUVirtualAddress();
            buildDesc.DestAccelerationStructureData = blas->GetGPUVirtualAddress();
            cmdList->BuildRaytracingAccelerationStructure(&buildDesc, 0, nullptr);
            D3D12_RESOURCE_BARRIER uavBars[2] = {
                makeUavBarrier(blas.Get()),
                makeUavBarrier(ovBlasScratch.Get())
            };
            cmdList->ResourceBarrier(2, uavBars);

            D3D12_RAYTRACING_INSTANCE_DESC inst = {};
            inst.Transform[0][0] = 1.0f;
            inst.Transform[1][1] = 1.0f;
            inst.Transform[2][2] = 1.0f;
            inst.InstanceID = 0;
            inst.InstanceMask = sg.instanceMask;
            inst.InstanceContributionToHitGroupIndex = 0;
            inst.Flags = D3D12_RAYTRACING_INSTANCE_FLAG_TRIANGLE_CULL_DISABLE;
            inst.AccelerationStructure = blas->GetGPUVirtualAddress();
            overlayTlasInstances.push_back(inst);
            overlayTlasFirstTri.push_back(sg.firstTri);
            overlayBlasList.push_back(blas);
        }

        // 6. Rebuild lightweight TLAS over base + overlay + live instances (~0.1ms!)
        // Isolate Select is local to a view. Keep all world BLASes and
        // their visibility records resident while drawing just this subset.
        std::vector<D3D12_RAYTRACING_INSTANCE_DESC> allInsts;
        std::vector<uint32_t> allFirstTris;
        if (!isolatedOnly) {
            allInsts = baseTlasInstances;
            allFirstTris = baseTlasFirstTri;
        }
        allInsts.insert(allInsts.end(), overlayTlasInstances.begin(), overlayTlasInstances.end());
        allFirstTris.insert(allFirstTris.end(), overlayTlasFirstTri.begin(), overlayTlasFirstTri.end());
        preparePickOwners(allInsts.size(), liveInstances);
        for (const auto& idesc : liveInstances) {
            if (idesc.meshIdx >= instMeshParts.size()) continue;
            for (const auto& part : instMeshParts[idesc.meshIdx]) {
                D3D12_RAYTRACING_INSTANCE_DESC inst = {};
                std::memcpy(&inst.Transform[0][0], idesc.transform, sizeof(float) * 12u);
                inst.InstanceID = 0;
                inst.InstanceMask = idesc.instanceMask;
                inst.InstanceContributionToHitGroupIndex = (idesc.overrideMatIdx >= 0) ? static_cast<UINT>(idesc.overrideMatIdx + 1) : 0u;
                inst.Flags = D3D12_RAYTRACING_INSTANCE_FLAG_TRIANGLE_CULL_DISABLE;
                inst.AccelerationStructure = part.blasGpuVA;
                allInsts.push_back(inst);
                allFirstTris.push_back(part.firstTri);
            }
        }
        // Maya can supply a valid, empty isolation set. A masked resident
        // BLAS gives D3D12 a valid TLAS without revealing any other objects.
        if (isolatedOnly && allInsts.empty()) {
            if (!baseTlasInstances.empty()) {
                auto masked = baseTlasInstances.front();
                masked.InstanceMask = 0u;
                allInsts.push_back(masked);
                allFirstTris.push_back(baseTlasFirstTri.front());
            } else {
                for (const auto& parts : instMeshParts) {
                    if (parts.empty()) continue;
                    D3D12_RAYTRACING_INSTANCE_DESC masked = {};
                    masked.Transform[0][0] = masked.Transform[1][1] = masked.Transform[2][2] = 1.0f;
                    masked.AccelerationStructure = parts.front().blasGpuVA;
                    allInsts.push_back(masked);
                    allFirstTris.push_back(0u);
                    break;
                }
            }
        }
        if (allInsts.empty() || !stageTlasInstances(allInsts, allFirstTris, false)) { return failAfterGrow(); }

        D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_INPUTS tlasIn = {};
        tlasIn.Type = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_TYPE_TOP_LEVEL;
        tlasIn.Flags = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_ALLOW_UPDATE
                     | D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PREFER_FAST_TRACE;
        tlasIn.NumDescs = tlasInstanceCount;
        tlasIn.DescsLayout = D3D12_ELEMENTS_LAYOUT_ARRAY;
        tlasIn.InstanceDescs = tlasInstUpload->GetGPUVirtualAddress();

        D3D12_RAYTRACING_ACCELERATION_STRUCTURE_PREBUILD_INFO tlasInfo = {};
        device->GetRaytracingAccelerationStructurePrebuildInfo(&tlasIn, &tlasInfo);
        const uint64_t needTlasScratch = std::max(tlasInfo.ScratchDataSizeInBytes, tlasInfo.UpdateScratchDataSizeInBytes);
        if (needTlasScratch > tlasScratchCapacity) {
            tlasScratchCapacity = std::max<uint64_t>(needTlasScratch * 2u, 4096u);
            auto rdTS = makeBufferDesc(tlasScratchCapacity, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
            if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdTS, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, nullptr, IID_PPV_ARGS(&tlasScratch)))) {
                return failAfterGrow();
            }
        }
        bool tlasRealloc = false;
        if (tlasInfo.ResultDataMaxSizeInBytes > tlasBufCapacity) {
            tlasBufCapacity = std::max<uint64_t>(tlasInfo.ResultDataMaxSizeInBytes * 2u, 4096u);
            auto rdTR = makeBufferDesc(tlasBufCapacity, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
            if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdTR, D3D12_RESOURCE_STATE_RAYTRACING_ACCELERATION_STRUCTURE, nullptr, IID_PPV_ARGS(&tlasBuf)))) {
                return failAfterGrow();
            }
            tlasRealloc = true;
        }
        D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_DESC tlasBuild = {};
        tlasBuild.Inputs = tlasIn;
        tlasBuild.ScratchAccelerationStructureData = tlasScratch->GetGPUVirtualAddress();
        tlasBuild.DestAccelerationStructureData = tlasBuf->GetGPUVirtualAddress();
        cmdList->BuildRaytracingAccelerationStructure(&tlasBuild, 0, nullptr);
        auto tlasBar = makeUavBarrier(tlasBuf.Get());
        cmdList->ResourceBarrier(1, &tlasBar);
        tlasSupportsRefit = true;
        tlasRefitCount = 0u;
        pendingInstTlas = false;

        cmdList->Close();
        ID3D12CommandList* lists[] = { cmdList.Get() };
        queue->ExecuteCommandLists(1, lists);
        waitGpu();

        if (tlasRealloc) {
            D3D12_SHADER_RESOURCE_VIEW_DESC tlasSrv = {};
            tlasSrv.ViewDimension = D3D12_SRV_DIMENSION_RAYTRACING_ACCELERATION_STRUCTURE;
            tlasSrv.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
            tlasSrv.RaytracingAccelerationStructure.Location = tlasBuf->GetGPUVirtualAddress();
            device->CreateShaderResourceView(nullptr, &tlasSrv, cpuHandle(kDescTlas));
        }

        hasAnyNonOpaqueOrTrans = false;
        hasAnyVolumeMesh = false;
        hasMappedVolume = false;
        for (const auto& m : materials) {
            if ((m.flags & 128u) != 0u) {
                hasAnyVolumeMesh = true;
                hasMappedVolume |= m.transProjLayer >= 0;
                hasAnyNonOpaqueOrTrans = true;
            } else if (m.opacity < 0.995f || m.opacityTexIdx >= 0 || m.transmission > 0.001f || m.transTexIdx >= 0) {
                hasAnyNonOpaqueOrTrans = true;
            }
        }
        sampleIdx = 0;
        oidnAuxDirty = true;
        nextCpuOidnTarget = 16u;
        dlssResetPending = true;
        ovLayoutRendered = false;
        instLayoutRendered = false;
        lastRtxMvecValid = false;
        rtSlots[0].hasVolHistory = false;
        rtSlots[1].hasVolHistory = false;
        return true;
    }

    // Ultra-fast (~1-4ms) incremental Dynamic BLAS rebuild + optional Static NaN-retirement refit + Overlay + TLAS update
    bool updateDynamicAndOverlay(
        const RtxGeometryGroup& dynBoth,
        const RtxGeometryGroup& dynShadowOnly,
        const RtxGeometryGroup& dynPrimaryOnly,
        const RtxGeometryGroup& ovBoth,
        const RtxGeometryGroup& ovShadowOnly,
        const RtxGeometryGroup& ovPrimaryOnly,
        const std::vector<RtxVertRange>& retiredStaticVertRanges,
        const std::vector<RtxMaterial>& materials,
        const std::vector<RtxTextureUpload>& textures,
        const std::vector<RtxTriMatPatch>& triMatPatches,
        const std::vector<RtxInstanceDesc>& liveInstances,
        bool reuseExistingDyn = false
    ) {
        // Split scenes rebuild geometry on topology edits. A refit of a gathered
        // position stream with global indices is not a valid DXR update.
        if (!available || !hasScene || vbHigh || !vbBuf || !ibBuf || !triMatBuf || !matBuf) return false;
        if (materials.empty() || materials.size() > matCapCount) return false;

        struct SubRec {
            uint32_t firstIndex;
            uint32_t indexCount;
            uint32_t firstTri;
            uint8_t instanceMask;
            bool opaque;
        };

        std::vector<RtxVertex> dVerts;
        std::vector<uint32_t> dIndices;
        std::vector<uint32_t> dTriMats;
        std::vector<SubRec> dSubs;
        if (!reuseExistingDyn) {
            auto appendDyn = [&](const RtxGeometryGroup& g, uint8_t mask) {
                if (g.vertices.empty()) return;
                uint32_t vBase = dynVertStart + static_cast<uint32_t>(dVerts.size());
                dVerts.insert(dVerts.end(), g.vertices.begin(), g.vertices.end());
                auto addPart = [&](const std::vector<uint32_t>& idx, const std::vector<uint32_t>& tm, bool opaque) {
                    if (idx.size() < 3 || tm.empty()) return;
                    SubRec sg;
                    sg.firstIndex = dynIdxStart + static_cast<uint32_t>(dIndices.size());
                    sg.indexCount = static_cast<uint32_t>(idx.size());
                    sg.firstTri = dynTriStart + static_cast<uint32_t>(dTriMats.size());
                    sg.instanceMask = mask;
                    sg.opaque = opaque;
                    dSubs.push_back(sg);
                    dIndices.reserve(dIndices.size() + idx.size());
                    for (uint32_t i : idx) dIndices.push_back(i + vBase);
                    dTriMats.insert(dTriMats.end(), tm.begin(), tm.end());
                };
                addPart(g.opaqueIndices, g.opaqueTriMats, true);
                addPart(g.nonOpaqueIndices, g.nonOpaqueTriMats, false);
            };
            appendDyn(dynBoth, 0x07u);
            appendDyn(dynShadowOnly, 0x06u);
            appendDyn(dynPrimaryOnly, 0x05u);

            if (dVerts.size() > dynVertCap || dIndices.size() > dynIdxCap || dTriMats.size() > dynTriCap) {
                return false; // Overflowed dynamic headroom -> caller falls back to uploadScene() with larger cap
            }
        }

        std::vector<RtxVertex> ovVerts;
        std::vector<uint32_t> ovIndices;
        std::vector<uint32_t> ovTriMats;
        std::vector<SubRec> ovSubs;
        auto appendOv = [&](const RtxGeometryGroup& g, uint8_t mask) {
            if (g.vertices.empty()) return;
            uint32_t vBase = overlayVertStart + static_cast<uint32_t>(ovVerts.size());
            ovVerts.insert(ovVerts.end(), g.vertices.begin(), g.vertices.end());
            auto addPart = [&](const std::vector<uint32_t>& idx, const std::vector<uint32_t>& tm, bool opaque) {
                if (idx.size() < 3 || tm.empty()) return;
                SubRec sg;
                sg.firstIndex = overlayIdxStart + static_cast<uint32_t>(ovIndices.size());
                sg.indexCount = static_cast<uint32_t>(idx.size());
                sg.firstTri = overlayTriStart + static_cast<uint32_t>(ovTriMats.size());
                sg.instanceMask = mask;
                sg.opaque = opaque;
                ovSubs.push_back(sg);
                ovIndices.reserve(ovIndices.size() + idx.size());
                for (uint32_t i : idx) ovIndices.push_back(i + vBase);
                ovTriMats.insert(ovTriMats.end(), tm.begin(), tm.end());
            };
            addPart(g.opaqueIndices, g.opaqueTriMats, true);
            addPart(g.nonOpaqueIndices, g.nonOpaqueTriMats, false);
        };
        appendOv(ovBoth, 0x07u);
        appendOv(ovShadowOnly, 0x06u);
        appendOv(ovPrimaryOnly, 0x05u);

        constexpr uint64_t kMaxBufBytes = 2147483648ull - 4096ull;
        if (static_cast<uint64_t>(overlayVertStart) + ovVerts.size() > kMaxSceneVertices ||
            (static_cast<uint64_t>(overlayIdxStart) + ovIndices.size()) * sizeof(uint32_t) > kMaxBufBytes ||
            (static_cast<uint64_t>(overlayTriStart) + ovTriMats.size()) * sizeof(uint32_t) > kMaxBufBytes) {
            return false;
        }

        // Validate static NaN-retirement capability BEFORE waitGpu() / cmdList->Reset() so we NEVER
        // leave cmdList open or mutate pendingDynRefit if we must fall back to full uploadScene()!
        size_t totalNanVerts = 0;
        bool invalidNanRange = false;
        for (const auto& r : retiredStaticVertRanges) {
            if (r.vertCount == 0) continue;
            if (r.firstVert + r.vertCount > staticVertCount) {
                invalidNanRange = true;
                break;
            }
            totalNanVerts += r.vertCount;
        }
        if (invalidNanRange || (totalNanVerts > 0 && staticBlasRecords.empty())) {
            return false;
        }

        waitGpu();
        // Even with identical dynamic bindings, static visibility or overlay
        // membership can change here.
        playbackImages.clear();
        playbackImageBytes = 0;
        if (!reuseExistingDyn) {
            clearPlaybackCache();
            pendingDynRefit = false;
            pendingDynUvOnly = false;
            pendingDynStart = pendingDynCount = 0;
            dynStagingSeeded = false;
        }
        pendingOvRefit = false;
        pendingOvUvOnly = false;
        pendingOvStart = pendingOvCount = 0;
        ovStagingSeeded = false;

        cmdAlloc->Reset();
        cmdList->Reset(cmdAlloc.Get(), nullptr);
        std::vector<ComPtr<ID3D12Resource>> keepAlive;
        const bool needGrowOv = (overlayVertStart + ovVerts.size() > vbCapVerts) ||
                                (overlayIdxStart + ovIndices.size() > ibCapIndices) ||
                                (overlayTriStart + ovTriMats.size() > tmCapTris);
        if (needGrowOv) {
            if (!growOverlayBuffers(
                    static_cast<uint32_t>(ovVerts.size()),
                    static_cast<uint32_t>(ovIndices.size()),
                    static_cast<uint32_t>(ovTriMats.size()),
                    keepAlive)) {
                cmdList->Close();
                return false;
            }
        }
        auto failAfterGrow = [&]() -> bool {
            cmdList->Close();
            if (needGrowOv) hasScene = false;
            return false;
        };
        if (reuseExistingDyn && pendingDynRefit) {
            recordPendingDynRefit(cmdList.Get(), false);
        }

        // 1. Upload materials (reuse persistent matStagingBuf -> zero Upload-heap alloc!)
        {
            const uint32_t matCount = static_cast<uint32_t>(materials.size());
            const size_t matBytes = static_cast<size_t>(matCount) * sizeof(RtxMaterial);
            if (matCount > matStagingCap || !matStagingBuf || !matStagingPtr) {
                if (matStagingBuf && matStagingPtr) { matStagingBuf->Unmap(0, nullptr); matStagingPtr = nullptr; }
                if (matStagingBuf) keepAlive.push_back(matStagingBuf);
                matStagingBuf.Reset();
                matStagingCap = std::max<uint32_t>(matCapCount, matCount);
                if (!createUploadBuffer(nullptr, static_cast<size_t>(matStagingCap) * sizeof(RtxMaterial), matStagingBuf)) {
                    return failAfterGrow();
                }
                D3D12_RANGE zMat = { 0, 0 };
                matStagingBuf->Map(0, &zMat, reinterpret_cast<void**>(&matStagingPtr));
            }
            std::memcpy(matStagingPtr, materials.data(), matBytes);
            pendingMatUpload = false;
            auto b1 = makeTransition(matBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST);
            cmdList->ResourceBarrier(1, &b1);
            cmdList->CopyBufferRegion(matBuf.Get(), 0, matStagingBuf.Get(), 0, matBytes);
            auto b2 = makeTransition(matBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
            cmdList->ResourceBarrier(1, &b2);
        }

        // 2. Patch base triMat slices if any static mesh changed shader
        if (!triMatPatches.empty()) {
            size_t totalPatchTris = 0;
            for (const auto& p : triMatPatches) totalPatchTris += p.triMats.size();
            if (totalPatchTris > 0) {
                std::vector<uint32_t> flat;
                flat.reserve(totalPatchTris);
                for (const auto& p : triMatPatches) flat.insert(flat.end(), p.triMats.begin(), p.triMats.end());
                ComPtr<ID3D12Resource> stPatch;
                if (!createUploadBuffer(flat.data(), flat.size() * sizeof(uint32_t), stPatch)) { return failAfterGrow(); }
                keepAlive.push_back(stPatch);
                auto b1 = makeTransition(triMatBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST);
                cmdList->ResourceBarrier(1, &b1);
                size_t srcOff = 0;
                for (const auto& p : triMatPatches) {
                    if (p.triMats.empty()) continue;
                    if (p.firstTri + p.triMats.size() <= dynTriStart) {
                        cmdList->CopyBufferRegion(
                            triMatBuf.Get(), static_cast<uint64_t>(p.firstTri) * sizeof(uint32_t),
                            stPatch.Get(), static_cast<uint64_t>(srcOff) * sizeof(uint32_t),
                            static_cast<uint64_t>(p.triMats.size()) * sizeof(uint32_t));
                    }
                    srcOff += p.triMats.size();
                }
                auto b2 = makeTransition(triMatBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
                cmdList->ResourceBarrier(1, &b2);
            }
        }

        // 3. Batch all VB/IB/TriMat uploads (NaN retirement + Dynamic region + Overlay region)
        // (totalNanVerts & staticBlasRecords availability already validated before cmdList->Reset()!)
        const bool hasNan = (totalNanVerts > 0);
        const bool hasDyn = (!dVerts.empty() && !dIndices.empty());
        const bool hasOv = (!ovVerts.empty() && !ovIndices.empty());

        if (hasNan || hasDyn || hasOv) {
            D3D12_RESOURCE_BARRIER toCopy[3] = {
                makeTransition(vbBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST),
                makeTransition(ibBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST),
                makeTransition(triMatBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST)
            };
            cmdList->ResourceBarrier(3, toCopy);

            if (hasNan) {
                // Collapse retired static mesh vertices to finite zero-area degenerate triangles at (0,0,0).
                // Unlike NaN inactive primitives (which are illegal to transition during DXR 1.1 PERFORM_UPDATE),
                // finite zero-area triangles refit cleanly and reliably on every driver and never intersect rays.
                RtxVertex zeroV = {};
                zeroV.pos[0] = 0.0f; zeroV.pos[1] = 0.0f; zeroV.pos[2] = 0.0f;
                std::vector<RtxVertex> nanBuf(totalNanVerts, zeroV);
                ComPtr<ID3D12Resource> stNan;
                if (!createUploadBuffer(nanBuf.data(), nanBuf.size() * sizeof(RtxVertex), stNan)) { return failAfterGrow(); }
                keepAlive.push_back(stNan);
                size_t srcVert = 0;
                for (const auto& r : retiredStaticVertRanges) {
                    if (r.vertCount == 0 || r.firstVert + r.vertCount > staticVertCount) continue;
                    copyVertexRange(cmdList.Get(), vbBuf.Get(), vbHigh.Get(), static_cast<uint64_t>(r.firstVert) * sizeof(RtxVertex),
                        stNan.Get(), static_cast<uint64_t>(srcVert) * sizeof(RtxVertex),
                        static_cast<uint64_t>(r.vertCount) * sizeof(RtxVertex));
                    srcVert += r.vertCount;
                }
            }
            if (hasDyn) {
                if (dVerts.size() <= dynVbStagingCap && dynVbStaging && dynVbStagingPtr) {
                    std::memcpy(dynVbStagingPtr, dVerts.data(), dVerts.size() * sizeof(RtxVertex));
                    copyVertexRange(cmdList.Get(), vbBuf.Get(), vbHigh.Get(), static_cast<uint64_t>(dynVertStart) * sizeof(RtxVertex), dynVbStaging.Get(), 0, dVerts.size() * sizeof(RtxVertex));
                } else {
                    ComPtr<ID3D12Resource> stDV;
                    if (!createUploadBuffer(dVerts.data(), dVerts.size() * sizeof(RtxVertex), stDV)) { return failAfterGrow(); }
                    keepAlive.push_back(stDV);
                    copyVertexRange(cmdList.Get(), vbBuf.Get(), vbHigh.Get(), static_cast<uint64_t>(dynVertStart) * sizeof(RtxVertex), stDV.Get(), 0, dVerts.size() * sizeof(RtxVertex));
                }
                ComPtr<ID3D12Resource> stDI, stDT;
                if (!createUploadBuffer(dIndices.data(), dIndices.size() * sizeof(uint32_t), stDI) ||
                    !createUploadBuffer(dTriMats.data(), dTriMats.size() * sizeof(uint32_t), stDT)) {
                    return failAfterGrow();
                }
                keepAlive.push_back(stDI); keepAlive.push_back(stDT);
                cmdList->CopyBufferRegion(ibBuf.Get(), static_cast<uint64_t>(dynIdxStart) * sizeof(uint32_t), stDI.Get(), 0, dIndices.size() * sizeof(uint32_t));
                cmdList->CopyBufferRegion(triMatBuf.Get(), static_cast<uint64_t>(dynTriStart) * sizeof(uint32_t), stDT.Get(), 0, dTriMats.size() * sizeof(uint32_t));
            }
            if (hasOv) {
                if (!ensureOverlayStaging(
                        static_cast<uint32_t>(ovVerts.size()),
                        static_cast<uint32_t>(ovIndices.size()),
                        static_cast<uint32_t>(ovTriMats.size()),
                        keepAlive)) {
                    return failAfterGrow();
                }
                std::memcpy(ovVbStagingPtr, ovVerts.data(), ovVerts.size() * sizeof(RtxVertex));
                std::memcpy(ovIbStagingPtr, ovIndices.data(), ovIndices.size() * sizeof(uint32_t));
                std::memcpy(ovTmStagingPtr, ovTriMats.data(), ovTriMats.size() * sizeof(uint32_t));
                ovStagingSeeded = true;
                copyVertexRange(cmdList.Get(), vbBuf.Get(), vbHigh.Get(), static_cast<uint64_t>(overlayVertStart) * sizeof(RtxVertex), ovVbStaging.Get(), 0, ovVerts.size() * sizeof(RtxVertex));
                cmdList->CopyBufferRegion(ibBuf.Get(), static_cast<uint64_t>(overlayIdxStart) * sizeof(uint32_t), ovIbStaging.Get(), 0, ovIndices.size() * sizeof(uint32_t));
                cmdList->CopyBufferRegion(triMatBuf.Get(), static_cast<uint64_t>(overlayTriStart) * sizeof(uint32_t), ovTmStaging.Get(), 0, ovTriMats.size() * sizeof(uint32_t));
            }

            D3D12_RESOURCE_BARRIER toSrv[3] = {
                makeTransition(vbBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
                makeTransition(ibBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
                makeTransition(triMatBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE)
            };
            cmdList->ResourceBarrier(3, toSrv);
        }

        // 4. Upload any new/dirty textures
        uploadDirtyTextures(textures, keepAlive);

        auto hpDef = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);

        // 5. Fast DXR 1.1 PERFORM_UPDATE refit (or single-chunk rebuild for >8M compacted scenes) ONLY on overlapping static chunks!
        if (hasNan) {
            for (auto& sr : staticBlasRecords) {
                bool overlaps = false;
                for (const auto& r : retiredStaticVertRanges) {
                    if (r.vertCount == 0) continue;
                    const uint32_t rEnd = r.firstVert + r.vertCount - 1u;
                    if (r.firstVert <= sr.maxVert && rEnd >= sr.minVert) {
                        overlaps = true;
                        break;
                    }
                }
                if (!overlaps) continue;

                D3D12_RAYTRACING_GEOMETRY_DESC gd = {};
                gd.Type = D3D12_RAYTRACING_GEOMETRY_TYPE_TRIANGLES;
                gd.Flags = sr.opaque ? D3D12_RAYTRACING_GEOMETRY_FLAG_OPAQUE : D3D12_RAYTRACING_GEOMETRY_FLAG_NONE;
                gd.Triangles.VertexBuffer.StartAddress = vbBuf->GetGPUVirtualAddress();
                gd.Triangles.VertexBuffer.StrideInBytes = sizeof(RtxVertex);
                gd.Triangles.VertexCount = sr.blasVertexCount ? sr.blasVertexCount : std::max(dynVertStart, 1u);
                gd.Triangles.VertexFormat = DXGI_FORMAT_R32G32B32_FLOAT;
                gd.Triangles.IndexBuffer = ibBuf->GetGPUVirtualAddress() + static_cast<uint64_t>(sr.firstIndex) * sizeof(uint32_t);
                gd.Triangles.IndexCount = sr.indexCount;
                gd.Triangles.IndexFormat = DXGI_FORMAT_R32_UINT;

                if (sr.updatable && staticBlasScratch) {
                    D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_INPUTS inputs = {};
                    inputs.Type = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_TYPE_BOTTOM_LEVEL;
                    inputs.Flags = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_ALLOW_UPDATE
                                 | D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PERFORM_UPDATE
                                 | D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PREFER_FAST_TRACE;
                    inputs.NumDescs = 1;
                    inputs.DescsLayout = D3D12_ELEMENTS_LAYOUT_ARRAY;
                    inputs.pGeometryDescs = &gd;

                    D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_DESC refitDesc = {};
                    refitDesc.Inputs = inputs;
                    refitDesc.SourceAccelerationStructureData = sr.blas->GetGPUVirtualAddress() + sr.byteOffset;
                    refitDesc.DestAccelerationStructureData = refitDesc.SourceAccelerationStructureData;
                    refitDesc.ScratchAccelerationStructureData = staticBlasScratch->GetGPUVirtualAddress();
                    cmdList->BuildRaytracingAccelerationStructure(&refitDesc, 0, nullptr);

                    D3D12_RESOURCE_BARRIER uavBars[2] = {
                        makeUavBarrier(sr.blas.Get()),
                        makeUavBarrier(staticBlasScratch.Get())
                    };
                    cmdList->ResourceBarrier(2, uavBars);
                } else {
                    // Compacted mega-scene chunk (>8M tris): rebuild ONLY this single <=2M-tri chunk (~15ms vs 10s full uploadScene!)
                    D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_INPUTS inputs = {};
                    inputs.Type = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_TYPE_BOTTOM_LEVEL;
                    inputs.Flags = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PREFER_FAST_BUILD;
                    inputs.NumDescs = 1;
                    inputs.DescsLayout = D3D12_ELEMENTS_LAYOUT_ARRAY;
                    inputs.pGeometryDescs = &gd;

                    D3D12_RAYTRACING_ACCELERATION_STRUCTURE_PREBUILD_INFO info = {};
                    device->GetRaytracingAccelerationStructurePrebuildInfo(&inputs, &info);
                    ComPtr<ID3D12Resource> tmpScratch, newBlas;
                    auto rdSc = makeBufferDesc(std::max<uint64_t>(info.ScratchDataSizeInBytes, 256u), D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
                    auto rdBl = makeBufferDesc(std::max<uint64_t>(info.ResultDataMaxSizeInBytes, 256u), D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
                    if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdSc, D3D12_RESOURCE_STATE_COMMON, nullptr, IID_PPV_ARGS(&tmpScratch))) ||
                        FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdBl, D3D12_RESOURCE_STATE_RAYTRACING_ACCELERATION_STRUCTURE, nullptr, IID_PPV_ARGS(&newBlas)))) {
                        return failAfterGrow();
                    }
                    keepAlive.push_back(tmpScratch);
                    if (sr.blas) keepAlive.push_back(sr.blas);
                    D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_DESC buildDesc = {};
                    buildDesc.Inputs = inputs;
                    buildDesc.ScratchAccelerationStructureData = tmpScratch->GetGPUVirtualAddress();
                    buildDesc.DestAccelerationStructureData = newBlas->GetGPUVirtualAddress();
                    cmdList->BuildRaytracingAccelerationStructure(&buildDesc, 0, nullptr);
                    auto uBar = makeUavBarrier(newBlas.Get());
                    cmdList->ResourceBarrier(1, &uBar);
                    sr.blas = newBlas;
                    sr.byteOffset = 0;
                    if (sr.tlasSlotIdx < staticTlasInstances.size()) {
                        staticTlasInstances[sr.tlasSlotIdx].AccelerationStructure = newBlas->GetGPUVirtualAddress();
                    }
                }
            }
        }

        // 6. Rebuild tiny Dynamic BLAS(es) only when !reuseExistingDyn (ALLOW_UPDATE | PREFER_FAST_BUILD)
        if (!reuseExistingDyn) {
            dynBlasRecords.clear();
            dynTlasInstances.clear();
            dynTlasFirstTri.clear();
            dynVertCount = static_cast<uint32_t>(dVerts.size());
            const uint32_t dynBlasVerts = std::max(overlayVertStart, 1u);
            for (const auto& sg : dSubs) {
                D3D12_RAYTRACING_GEOMETRY_DESC gd = {};
                gd.Type = D3D12_RAYTRACING_GEOMETRY_TYPE_TRIANGLES;
                gd.Flags = sg.opaque ? D3D12_RAYTRACING_GEOMETRY_FLAG_OPAQUE : D3D12_RAYTRACING_GEOMETRY_FLAG_NONE;
                gd.Triangles.VertexBuffer.StartAddress = vbBuf->GetGPUVirtualAddress();
                gd.Triangles.VertexBuffer.StrideInBytes = sizeof(RtxVertex);
                gd.Triangles.VertexCount = dynBlasVerts;
                gd.Triangles.VertexFormat = DXGI_FORMAT_R32G32B32_FLOAT;
                gd.Triangles.IndexBuffer = ibBuf->GetGPUVirtualAddress() + static_cast<uint64_t>(sg.firstIndex) * sizeof(uint32_t);
                gd.Triangles.IndexCount = sg.indexCount;
                gd.Triangles.IndexFormat = DXGI_FORMAT_R32_UINT;

                D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_INPUTS inputs = {};
                inputs.Type = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_TYPE_BOTTOM_LEVEL;
                inputs.Flags = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_ALLOW_UPDATE
                             | D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PREFER_FAST_BUILD;
                inputs.NumDescs = 1;
                inputs.DescsLayout = D3D12_ELEMENTS_LAYOUT_ARRAY;
                inputs.pGeometryDescs = &gd;

                D3D12_RAYTRACING_ACCELERATION_STRUCTURE_PREBUILD_INFO info = {};
                device->GetRaytracingAccelerationStructurePrebuildInfo(&inputs, &info);
                uint64_t needScratch = std::max<uint64_t>(std::max(info.ScratchDataSizeInBytes, info.UpdateScratchDataSizeInBytes), 256u);
                if (needScratch > dynBlasScratchCap || !dynBlasScratch) {
                    ComPtr<ID3D12Resource> newScratch;
                    uint64_t nextCap = std::max<uint64_t>(needScratch * 2u, 4ull * 1024ull * 1024ull);
                    auto rdS = makeBufferDesc(nextCap, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
                    if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdS, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, nullptr, IID_PPV_ARGS(&newScratch)))) {
                        return failAfterGrow();
                    }
                    if (dynBlasScratch) keepAlive.push_back(dynBlasScratch);
                    dynBlasScratch = newScratch;
                    dynBlasScratchCap = nextCap;
                }
                ComPtr<ID3D12Resource> blas;
                auto rdBlas = makeBufferDesc(std::max<uint64_t>(info.ResultDataMaxSizeInBytes, 256u), D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
                if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdBlas, D3D12_RESOURCE_STATE_RAYTRACING_ACCELERATION_STRUCTURE, nullptr, IID_PPV_ARGS(&blas)))) {
                    return failAfterGrow();
                }
                D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_DESC buildDesc = {};
                buildDesc.Inputs = inputs;
                buildDesc.ScratchAccelerationStructureData = dynBlasScratch->GetGPUVirtualAddress();
                buildDesc.DestAccelerationStructureData = blas->GetGPUVirtualAddress();
                cmdList->BuildRaytracingAccelerationStructure(&buildDesc, 0, nullptr);
                D3D12_RESOURCE_BARRIER uavBars[2] = {
                    makeUavBarrier(blas.Get()),
                    makeUavBarrier(dynBlasScratch.Get())
                };
                cmdList->ResourceBarrier(2, uavBars);

                DynBlasRecord rec;
                rec.blas = blas;
                rec.firstIndex = sg.firstIndex;
                rec.indexCount = sg.indexCount;
                rec.blasVertexCount = dynBlasVerts;
                auto first = dIndices.begin() + (sg.firstIndex - dynIdxStart);
                auto range = std::minmax_element(first,first + sg.indexCount);
                rec.minVert = *range.first;
                rec.maxVert = *range.second;
                rec.opaque = sg.opaque;
                dynBlasRecords.push_back(rec);

                D3D12_RAYTRACING_INSTANCE_DESC inst = {};
                inst.Transform[0][0] = 1.0f;
                inst.Transform[1][1] = 1.0f;
                inst.Transform[2][2] = 1.0f;
                inst.InstanceID = 0;
                inst.InstanceMask = sg.instanceMask;
                inst.InstanceContributionToHitGroupIndex = 0;
                inst.Flags = D3D12_RAYTRACING_INSTANCE_FLAG_TRIANGLE_CULL_DISABLE;
                inst.AccelerationStructure = blas->GetGPUVirtualAddress();
                dynTlasInstances.push_back(inst);
                dynTlasFirstTri.push_back(sg.firstTri);
            }
        }

        // 7. Rebuild tiny Overlay BLAS(es) only (with ALLOW_UPDATE + persistent scratch for live vertex refit!)
        overlayBlasList.clear();
        overlayBlasRecords.clear();
        overlayTlasInstances.clear();
        overlayTlasFirstTri.clear();
        overlayVertCount = static_cast<uint32_t>(ovVerts.size());
        if (overlayVertCount > 0 && !hasOv) {
            ensureOverlayStaging(overlayVertCount, 0u, 0u, keepAlive);
        }
        for (const auto& sg : ovSubs) {
            D3D12_RAYTRACING_GEOMETRY_DESC gd = {};
            gd.Type = D3D12_RAYTRACING_GEOMETRY_TYPE_TRIANGLES;
            gd.Flags = sg.opaque ? D3D12_RAYTRACING_GEOMETRY_FLAG_OPAQUE : D3D12_RAYTRACING_GEOMETRY_FLAG_NONE;
            gd.Triangles.VertexBuffer.StartAddress = vbBuf->GetGPUVirtualAddress();
            gd.Triangles.VertexBuffer.StrideInBytes = sizeof(RtxVertex);
            gd.Triangles.VertexCount = vbCapVerts;
            gd.Triangles.VertexFormat = DXGI_FORMAT_R32G32B32_FLOAT;
            gd.Triangles.IndexBuffer = ibBuf->GetGPUVirtualAddress() + static_cast<uint64_t>(sg.firstIndex) * sizeof(uint32_t);
            gd.Triangles.IndexCount = sg.indexCount;
            gd.Triangles.IndexFormat = DXGI_FORMAT_R32_UINT;

            D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_INPUTS inputs = {};
            inputs.Type = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_TYPE_BOTTOM_LEVEL;
            inputs.Flags = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_ALLOW_UPDATE
                         | D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PREFER_FAST_BUILD;
            inputs.NumDescs = 1;
            inputs.DescsLayout = D3D12_ELEMENTS_LAYOUT_ARRAY;
            inputs.pGeometryDescs = &gd;

            D3D12_RAYTRACING_ACCELERATION_STRUCTURE_PREBUILD_INFO info = {};
            device->GetRaytracingAccelerationStructurePrebuildInfo(&inputs, &info);
            uint64_t needOvScratch = std::max<uint64_t>(std::max(info.ScratchDataSizeInBytes, info.UpdateScratchDataSizeInBytes), 256u);
            if (needOvScratch > ovBlasScratchCap || !ovBlasScratch) {
                ComPtr<ID3D12Resource> newScratch;
                uint64_t nextCap = std::max<uint64_t>(needOvScratch * 2u, 2ull * 1024ull * 1024ull);
                auto rdS = makeBufferDesc(nextCap, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
                if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdS, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, nullptr, IID_PPV_ARGS(&newScratch)))) {
                    return failAfterGrow();
                }
                if (ovBlasScratch) keepAlive.push_back(ovBlasScratch);
                ovBlasScratch = newScratch;
                ovBlasScratchCap = nextCap;
            }
            ComPtr<ID3D12Resource> blas;
            auto rdBlas = makeBufferDesc(std::max<uint64_t>(info.ResultDataMaxSizeInBytes, 256u), D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
            if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdBlas, D3D12_RESOURCE_STATE_RAYTRACING_ACCELERATION_STRUCTURE, nullptr, IID_PPV_ARGS(&blas)))) {
                return failAfterGrow();
            }
            D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_DESC buildDesc = {};
            buildDesc.Inputs = inputs;
            buildDesc.ScratchAccelerationStructureData = ovBlasScratch->GetGPUVirtualAddress();
            buildDesc.DestAccelerationStructureData = blas->GetGPUVirtualAddress();
            cmdList->BuildRaytracingAccelerationStructure(&buildDesc, 0, nullptr);
            D3D12_RESOURCE_BARRIER uavBars[2] = {
                makeUavBarrier(blas.Get()),
                makeUavBarrier(ovBlasScratch.Get())
            };
            cmdList->ResourceBarrier(2, uavBars);

            DynBlasRecord rec;
            rec.blas = blas;
            rec.firstIndex = sg.firstIndex;
            rec.indexCount = sg.indexCount;
            rec.blasVertexCount = vbCapVerts;
            rec.opaque = sg.opaque;
            overlayBlasRecords.push_back(rec);

            D3D12_RAYTRACING_INSTANCE_DESC inst = {};
            inst.Transform[0][0] = 1.0f;
            inst.Transform[1][1] = 1.0f;
            inst.Transform[2][2] = 1.0f;
            inst.InstanceID = 0;
            inst.InstanceMask = sg.instanceMask;
            inst.InstanceContributionToHitGroupIndex = 0;
            inst.Flags = D3D12_RAYTRACING_INSTANCE_FLAG_TRIANGLE_CULL_DISABLE;
            inst.AccelerationStructure = blas->GetGPUVirtualAddress();
            overlayTlasInstances.push_back(inst);
            overlayTlasFirstTri.push_back(sg.firstTri);
            overlayBlasList.push_back(blas);
        }

        // 8. Rebuild lightweight TLAS over static + dynamic + overlay + live instances (~0.1ms!)
        baseTlasInstances = staticTlasInstances;
        baseTlasInstances.insert(baseTlasInstances.end(), dynTlasInstances.begin(), dynTlasInstances.end());
        baseTlasFirstTri = staticTlasFirstTri;
        baseTlasFirstTri.insert(baseTlasFirstTri.end(), dynTlasFirstTri.begin(), dynTlasFirstTri.end());
        std::vector<D3D12_RAYTRACING_INSTANCE_DESC> allInsts = baseTlasInstances;
        std::vector<uint32_t> allFirstTris = baseTlasFirstTri;
        allInsts.insert(allInsts.end(), overlayTlasInstances.begin(), overlayTlasInstances.end());
        allFirstTris.insert(allFirstTris.end(), overlayTlasFirstTri.begin(), overlayTlasFirstTri.end());
        preparePickOwners(allInsts.size(), liveInstances);
        for (const auto& idesc : liveInstances) {
            if (idesc.meshIdx >= instMeshParts.size()) continue;
            for (const auto& part : instMeshParts[idesc.meshIdx]) {
                D3D12_RAYTRACING_INSTANCE_DESC inst = {};
                std::memcpy(&inst.Transform[0][0], idesc.transform, sizeof(float) * 12u);
                inst.InstanceID = 0;
                inst.InstanceMask = idesc.instanceMask;
                inst.InstanceContributionToHitGroupIndex = (idesc.overrideMatIdx >= 0) ? static_cast<UINT>(idesc.overrideMatIdx + 1) : 0u;
                inst.Flags = D3D12_RAYTRACING_INSTANCE_FLAG_TRIANGLE_CULL_DISABLE;
                inst.AccelerationStructure = part.blasGpuVA;
                allInsts.push_back(inst);
                allFirstTris.push_back(part.firstTri);
            }
        }
        if (allInsts.empty() || !stageTlasInstances(allInsts, allFirstTris, false)) { return failAfterGrow(); }

        D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_INPUTS tlasIn = {};
        tlasIn.Type = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_TYPE_TOP_LEVEL;
        tlasIn.Flags = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_ALLOW_UPDATE
                     | D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PREFER_FAST_TRACE;
        tlasIn.NumDescs = tlasInstanceCount;
        tlasIn.DescsLayout = D3D12_ELEMENTS_LAYOUT_ARRAY;
        tlasIn.InstanceDescs = tlasInstUpload->GetGPUVirtualAddress();

        D3D12_RAYTRACING_ACCELERATION_STRUCTURE_PREBUILD_INFO tlasInfo = {};
        device->GetRaytracingAccelerationStructurePrebuildInfo(&tlasIn, &tlasInfo);
        const uint64_t needTlasScratch = std::max(tlasInfo.ScratchDataSizeInBytes, tlasInfo.UpdateScratchDataSizeInBytes);
        if (needTlasScratch > tlasScratchCapacity) {
            tlasScratchCapacity = std::max<uint64_t>(needTlasScratch * 2u, 4096u);
            auto rdTS = makeBufferDesc(tlasScratchCapacity, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
            if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdTS, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, nullptr, IID_PPV_ARGS(&tlasScratch)))) {
                return failAfterGrow();
            }
        }
        bool tlasRealloc = false;
        if (tlasInfo.ResultDataMaxSizeInBytes > tlasBufCapacity) {
            tlasBufCapacity = std::max<uint64_t>(tlasInfo.ResultDataMaxSizeInBytes * 2u, 4096u);
            auto rdTR = makeBufferDesc(tlasBufCapacity, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
            if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdTR, D3D12_RESOURCE_STATE_RAYTRACING_ACCELERATION_STRUCTURE, nullptr, IID_PPV_ARGS(&tlasBuf)))) {
                return failAfterGrow();
            }
            tlasRealloc = true;
        }
        D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_DESC tlasBuild = {};
        tlasBuild.Inputs = tlasIn;
        tlasBuild.ScratchAccelerationStructureData = tlasScratch->GetGPUVirtualAddress();
        tlasBuild.DestAccelerationStructureData = tlasBuf->GetGPUVirtualAddress();
        cmdList->BuildRaytracingAccelerationStructure(&tlasBuild, 0, nullptr);
        auto tlasBar = makeUavBarrier(tlasBuf.Get());
        cmdList->ResourceBarrier(1, &tlasBar);
        tlasSupportsRefit = true;
        tlasRefitCount = 0u;
        pendingInstTlas = false;

        cmdList->Close();
        ID3D12CommandList* lists[] = { cmdList.Get() };
        queue->ExecuteCommandLists(1, lists);
        waitGpu();

        if (tlasRealloc) {
            D3D12_SHADER_RESOURCE_VIEW_DESC tlasSrv = {};
            tlasSrv.ViewDimension = D3D12_SRV_DIMENSION_RAYTRACING_ACCELERATION_STRUCTURE;
            tlasSrv.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
            tlasSrv.RaytracingAccelerationStructure.Location = tlasBuf->GetGPUVirtualAddress();
            device->CreateShaderResourceView(nullptr, &tlasSrv, cpuHandle(kDescTlas));
        }

        hasAnyNonOpaqueOrTrans = false;
        hasAnyVolumeMesh = false;
        hasMappedVolume = false;
        for (const auto& m : materials) {
            if ((m.flags & 128u) != 0u) {
                hasAnyVolumeMesh = true;
                hasMappedVolume |= m.transProjLayer >= 0;
                hasAnyNonOpaqueOrTrans = true;
            } else if (m.opacity < 0.995f || m.opacityTexIdx >= 0 || m.transmission > 0.001f || m.transTexIdx >= 0) {
                hasAnyNonOpaqueOrTrans = true;
            }
        }
        sampleIdx = 0;
        oidnAuxDirty = true;
        nextCpuOidnTarget = 16u;
        dlssResetPending = true;
        if (!reuseExistingDyn) dynLayoutRendered = false;
        ovLayoutRendered = false;
        instLayoutRendered = false;
        lastRtxMvecValid = false;
        rtSlots[0].hasVolHistory = false;
        rtSlots[1].hasVolHistory = false;
        return true;
    }

    // The image cache shares the mesh cache's DXGI budget. A hit still
    // submits geometry refits so a later miss sees the actual preceding pose.
    struct PlaybackImage {
        uint64_t state, pose, instances;
        ComPtr<ID3D12Resource> tex[3];
        float jitterX, jitterY;
    };
    std::vector<PlaybackImage> playbackImages;
    uint64_t playbackImageBytes = 0, playbackPose = 0, playbackInstances = 0;
    uint32_t playbackReplays = 0;
    bool imageAllocationFailed = false;

    void savePlaybackImage(uint64_t state, float x, float y,
                           ID3D12Resource* color, ID3D12Resource* depth, ID3D12Resource* fog) {
        if (!state || imageAllocationFailed || playbackImages.size() >= 512) return;
        ID3D12Resource* src[] = {color, depth, fog};
        const UINT n = fog ? 3 : 2;
        D3D12_RESOURCE_DESC desc[3] = {};
        uint64_t bytes = 0;
        for (UINT i=0; i<n; ++i) {
            desc[i] = src[i]->GetDesc();
            desc[i].Flags = D3D12_RESOURCE_FLAG_NONE;
            const auto size = device->GetResourceAllocationInfo(0, 1, &desc[i]).SizeInBytes;
            if (!size || size > playbackFrameBytes*playbackLimit) return;
            bytes += size;
        }
        if (bytes + playbackFrameBytes > playbackHeadroom ||
            bytes + playbackImageBytes + playbackFrameBytes*playbackSlots.size() >
            playbackFrameBytes*playbackLimit) return;
        PlaybackImage entry = {};
        entry.state = state;
        entry.pose = playbackPose;
        entry.instances = playbackInstances;
        entry.jitterX = x;
        entry.jitterY = y;
        auto heap = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
        for (UINT i=0; i<n; ++i) {
            if (FAILED(device->CreateCommittedResource(&heap,D3D12_HEAP_FLAG_NONE,&desc[i],
                    D3D12_RESOURCE_STATE_COPY_DEST,nullptr,IID_PPV_ARGS(&entry.tex[i])))) {
                imageAllocationFailed = true;
                return;
            }
        }
        for (UINT i=0; i<n; ++i) {
            cmdList->CopyResource(entry.tex[i].Get(), src[i]);
            auto ready = makeTransition(entry.tex[i].Get(),D3D12_RESOURCE_STATE_COPY_DEST,D3D12_RESOURCE_STATE_COPY_SOURCE);
            cmdList->ResourceBarrier(1,&ready);
        }
        playbackImages.push_back(std::move(entry));
        playbackImageBytes += bytes;
    }

    void clearPlaybackCache() {
        playbackImages.clear();
        playbackImageBytes = playbackPose = playbackReplays = 0;
        imageAllocationFailed = false;
        pendingPlaybackSlot = -1;
        pendingPlaybackFill = false;
        playbackSlots.clear();
        playbackFrameBytes = playbackLimit = playbackHeadroom = 0;
        playbackHits = playbackMisses = 0;
        playbackAllocationFailed = false;
    }

    void releasePlaybackCache() {
        // A pending hit is the only source of the next refit. Keep it alive
        // through submission, then retire it on the following idle tick.
        if (pendingPlaybackSlot >= 0 && pendingDynRefit) return;
        if (!playbackSlots.empty() || !playbackImages.empty()) waitGpu();
        clearPlaybackCache();
    }

    bool preparePlaybackCache(uint32_t count) {
        if (!available || !hasScene || !count || count != dynVertCount || pendingDynRefit) return false;
        const uint64_t bytes = uint64_t(count)*sizeof(RtxVertex);
        const uint64_t allocation = (bytes + 65535ull) & ~65535ull;
        DXGI_QUERY_VIDEO_MEMORY_INFO mem = {};
        const bool known = budgetAdapter && SUCCEEDED(budgetAdapter->QueryVideoMemoryInfo(
            0, DXGI_MEMORY_SEGMENT_GROUP_LOCAL, &mem)) && mem.Budget > 0;
        const uint64_t freeBytes = mem.Budget > mem.CurrentUsage ? mem.Budget - mem.CurrentUsage : 0;
        const uint64_t reserve = std::max<uint64_t>(2048ull << 20, mem.Budget / 4);
        if (!known || freeBytes < reserve || playbackFrameBytes != allocation) {
            releasePlaybackCache();
        }
        playbackHeadroom = freeBytes > reserve ? freeBytes-reserve : 0;
        playbackFrameBytes = allocation;
        // Half of the surplus is available for this scene. Keep a stable
        // ceiling while filling, and react to pressure before each allocation.
        if (known && !playbackLimit && freeBytes > reserve && !playbackAllocationFailed) {
            uint64_t slots = std::min<uint64_t>((freeBytes-reserve)/2/allocation, 512u);
            if (slots >= 4) playbackLimit = slots;
        }
        if (freeBytes < reserve + allocation && playbackLimit) {
            releasePlaybackCache();
            return false;
        }
        return playbackLimit != 0;
    }

    bool updatePlaybackVertices(const RtxVertex* verts, uint32_t count, uint64_t key, uint32_t start, uint32_t length) {
        if (vbHigh) return false; // Caller rebuilds the position stream for changed poses.
        const uint64_t bytes = uint64_t(count)*sizeof(RtxVertex);
        if (!playbackLimit || !key || pendingDynRefit) {
            waitPlaybackUpload();
            return updateDynamicVertices(verts,count,0,count,false);
        }
        for (size_t i=0; i<playbackSlots.size(); ++i) {
            if (playbackSlots[i].key != key) continue;
            if (!commitDynamicStaging(count,start,length,false)) return false;
            pendingPlaybackSlot = static_cast<int>(i);
            dynStagingSeeded = false;
            ++playbackHits;
            return true;
        }
        ++playbackMisses;
        waitPlaybackUpload();
        if (!updateDynamicVertices(verts,count,0,count,false)) return false;
        // Cold cache entries need the full snapshot, but the live VB and
        // its BLASes only need the region changed from the preceding frame.
        if (length && length <= count && start <= count-length) {
            pendingDynStart = start;
            pendingDynCount = length;
        }
        dynStagingSeeded = true;
        if ((playbackSlots.size()+1)*playbackFrameBytes + playbackImageBytes >
            playbackLimit*playbackFrameBytes) return true;
        auto heap = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
        auto desc = makeBufferDesc(bytes);
        PlaybackSlot slot = {};
        if (FAILED(device->CreateCommittedResource(&heap,D3D12_HEAP_FLAG_NONE,&desc,
                D3D12_RESOURCE_STATE_COPY_DEST,nullptr,IID_PPV_ARGS(&slot.vertices)))) {
            releasePlaybackCache();
            playbackFrameBytes = (bytes + 65535ull) & ~65535ull;
            playbackAllocationFailed = true;
            return true;
        }
        slot.key = key;
        pendingPlaybackSlot = static_cast<int>(playbackSlots.size());
        pendingPlaybackFill = true;
        playbackSlots.push_back(std::move(slot));
        return true;
    }

    void supersedePlaybackUpload(const RtxVertex* verts, uint32_t count) {
        if (pendingPlaybackSlot < 0 || !verts) return;
        // A second update arrived before the first was submitted. Merge
        // from the CPU mirror, never from an uninitialized cache allocation.
        if (pendingPlaybackFill) playbackSlots.pop_back();
        pendingPlaybackSlot = -1;
        pendingPlaybackFill = false;
        std::memcpy(dynVbStagingPtr, verts, size_t(count)*sizeof(RtxVertex));
        dynStagingSeeded = true;
    }

    RtxVertex* beginDynamicStaging(const RtxVertex* seedVerts, uint32_t expectedCount) {
        if (!available || !hasScene || expectedCount == 0 || expectedCount != dynVertCount) return nullptr;
        if (!dynVbStaging || !dynVbStagingPtr || expectedCount > dynVbStagingCap || !dynBlasScratch || dynBlasRecords.empty() || !tlasBuf || !tlasScratch || !tlasInstUpload) {
            return nullptr;
        }
        supersedePlaybackUpload(seedVerts, expectedCount);
        if (!dynStagingSeeded && seedVerts) {
            std::memcpy(dynVbStagingPtr, seedVerts, static_cast<size_t>(expectedCount) * sizeof(RtxVertex));
            dynStagingSeeded = true;
        }
        return reinterpret_cast<RtxVertex*>(dynVbStagingPtr);
    }

    bool commitDynamicStaging(uint32_t expectedCount, uint32_t dirtyStart, uint32_t dirtyCount, bool uvOnly = false) {
        if (vbHigh) return false; // Caller rebuilds the position stream for changed poses.
        if (!available || !hasScene || expectedCount == 0 || expectedCount != dynVertCount) return false;
        if (!dynVbStaging || !dynVbStagingPtr || expectedCount > dynVbStagingCap || !dynBlasScratch || dynBlasRecords.empty() || !tlasBuf || !tlasScratch || !tlasInstUpload) {
            return false;
        }
        uint32_t sStart = 0u;
        uint32_t sCount = expectedCount;
        if (dirtyCount > 0u && dirtyStart + dirtyCount <= expectedCount) {
            sStart = dirtyStart;
            sCount = dirtyCount;
        }
        if (pendingDynRefit) {
            uint32_t curEnd = pendingDynStart + pendingDynCount;
            uint32_t newStart = std::min(pendingDynStart, sStart);
            uint32_t newEnd = std::max(curEnd, sStart + sCount);
            pendingDynStart = newStart;
            pendingDynCount = newEnd - newStart;
            pendingDynUvOnly = pendingDynUvOnly && uvOnly;
        } else {
            pendingDynRefit = true;
            pendingDynUvOnly = uvOnly;
            pendingDynStart = sStart;
            pendingDynCount = sCount;
        }
        sampleIdx = 0;
        oidnAuxDirty = true;
        nextCpuOidnTarget = 16u;
        return true;
    }

    // Ultra-fast (<0.2ms CPU + fused GPU Refit inside renderFrame!) dynamic vertex staging
    bool updateDynamicVertices(const RtxVertex* dynVerts, uint32_t count, uint32_t dirtyStart = 0u, uint32_t dirtyCount = 0u, bool uvOnly = false) {
        if (vbHigh) return false; // Caller rebuilds the position stream for changed poses.
        if (!available || !hasScene || !dynVerts || count == 0 || count != dynVertCount) return false;
        if (!dynVbStaging || !dynVbStagingPtr || count > dynVbStagingCap || !dynBlasScratch || dynBlasRecords.empty() || !tlasBuf || !tlasScratch || !tlasInstUpload) {
            return false;
        }

        supersedePlaybackUpload(dynVerts, count);
        uint32_t sStart = 0u;
        uint32_t sCount = count;
        if (dirtyCount > 0u && dirtyStart + dirtyCount <= count) {
            sStart = dirtyStart;
            sCount = dirtyCount;
        }
        const uint64_t copyOffsetBytes = static_cast<uint64_t>(sStart) * sizeof(RtxVertex);
        const uint64_t copyBytes = static_cast<uint64_t>(sCount) * sizeof(RtxVertex);
        std::memcpy(dynVbStagingPtr + copyOffsetBytes, dynVerts + sStart, static_cast<size_t>(copyBytes));

        if (pendingDynRefit) {
            uint32_t curEnd = pendingDynStart + pendingDynCount;
            uint32_t newStart = std::min(pendingDynStart, sStart);
            uint32_t newEnd = std::max(curEnd, sStart + sCount);
            pendingDynStart = newStart;
            pendingDynCount = newEnd - newStart;
            pendingDynUvOnly = pendingDynUvOnly && uvOnly;
        } else {
            pendingDynRefit = true;
            pendingDynUvOnly = uvOnly;
            pendingDynStart = sStart;
            pendingDynCount = sCount;
        }

        sampleIdx = 0;
        oidnAuxDirty = true;
        nextCpuOidnTarget = 16u;
        return true;
    }

    RtxVertex* beginOverlayStaging(const RtxVertex* seedVerts, uint32_t expectedCount) {
        if (!available || !hasScene || expectedCount == 0 || expectedCount != overlayVertCount) return nullptr;
        if (!ovVbStaging || !ovVbStagingPtr || expectedCount > ovVbStagingCap || !ovBlasScratch || overlayBlasRecords.empty() || !tlasBuf || !tlasScratch || !tlasInstUpload) {
            return nullptr;
        }
        if (!ovStagingSeeded && seedVerts) {
            std::memcpy(ovVbStagingPtr, seedVerts, static_cast<size_t>(expectedCount) * sizeof(RtxVertex));
            ovStagingSeeded = true;
        }
        return reinterpret_cast<RtxVertex*>(ovVbStagingPtr);
    }

    bool commitOverlayStaging(uint32_t expectedCount, uint32_t dirtyStart, uint32_t dirtyCount, bool uvOnly = false) {
        if (!available || !hasScene || expectedCount == 0 || expectedCount != overlayVertCount) return false;
        if (!ovVbStaging || !ovVbStagingPtr || expectedCount > ovVbStagingCap || !ovBlasScratch || overlayBlasRecords.empty() || !tlasBuf || !tlasScratch || !tlasInstUpload) {
            return false;
        }
        uint32_t sStart = 0u;
        uint32_t sCount = expectedCount;
        if (dirtyCount > 0u && dirtyStart + dirtyCount <= expectedCount) {
            sStart = dirtyStart;
            sCount = dirtyCount;
        }
        if (pendingOvRefit) {
            uint32_t curEnd = pendingOvStart + pendingOvCount;
            uint32_t newStart = std::min(pendingOvStart, sStart);
            uint32_t newEnd = std::max(curEnd, sStart + sCount);
            pendingOvStart = newStart;
            pendingOvCount = newEnd - newStart;
            pendingOvUvOnly = pendingOvUvOnly && uvOnly;
        } else {
            pendingOvRefit = true;
            pendingOvUvOnly = uvOnly;
            pendingOvStart = sStart;
            pendingOvCount = sCount;
        }
        sampleIdx = 0;
        oidnAuxDirty = true;
        nextCpuOidnTarget = 16u;
        return true;
    }

    bool updateOverlayVertices(const RtxVertex* ovVerts, uint32_t count, uint32_t dirtyStart = 0u, uint32_t dirtyCount = 0u, bool uvOnly = false) {
        if (!available || !hasScene || !ovVerts || count == 0 || count != overlayVertCount) return false;
        if (!ovVbStaging || !ovVbStagingPtr || count > ovVbStagingCap || !ovBlasScratch || overlayBlasRecords.empty() || !tlasBuf || !tlasScratch || !tlasInstUpload) {
            return false;
        }

        uint32_t sStart = 0u;
        uint32_t sCount = count;
        if (dirtyCount > 0u && dirtyStart + dirtyCount <= count) {
            sStart = dirtyStart;
            sCount = dirtyCount;
        }
        const uint64_t copyOffsetBytes = static_cast<uint64_t>(sStart) * sizeof(RtxVertex);
        const uint64_t copyBytes = static_cast<uint64_t>(sCount) * sizeof(RtxVertex);
        std::memcpy(ovVbStagingPtr + copyOffsetBytes, ovVerts + sStart, static_cast<size_t>(copyBytes));

        if (pendingOvRefit) {
            uint32_t curEnd = pendingOvStart + pendingOvCount;
            uint32_t newStart = std::min(pendingOvStart, sStart);
            uint32_t newEnd = std::max(curEnd, sStart + sCount);
            pendingOvStart = newStart;
            pendingOvCount = newEnd - newStart;
            pendingOvUvOnly = pendingOvUvOnly && uvOnly;
        } else {
            pendingOvRefit = true;
            pendingOvUvOnly = uvOnly;
            pendingOvStart = sStart;
            pendingOvCount = sCount;
        }

        sampleIdx = 0;
        oidnAuxDirty = true;
        nextCpuOidnTarget = 16u;
        return true;
    }

    bool updateStaticVerticesRange(uint32_t firstVert, const RtxVertex* verts, uint32_t vertCount) {
        if (!available || !hasScene || !verts || vertCount == 0u || firstVert + vertCount > staticVertCount) return false;
        for (auto& p : pendingStaticUvPatches) {
            if (p.firstVert == firstVert && p.verts.size() == vertCount) {
                std::memcpy(p.verts.data(), verts, static_cast<size_t>(vertCount) * sizeof(RtxVertex));
                sampleIdx = 0;
                oidnAuxDirty = true;
                nextCpuOidnTarget = 16u;
                return true;
            }
        }
        StaticUvPatch patch;
        patch.firstVert = firstVert;
        patch.verts.assign(verts, verts + vertCount);
        pendingStaticUvPatches.push_back(std::move(patch));
        sampleIdx = 0;
        oidnAuxDirty = true;
        nextCpuOidnTarget = 16u;
        return true;
    }

    void recordPendingMatUpload(ID3D12GraphicsCommandList4* cl) {
        if (!pendingMatUpload || pendingMatCount == 0u || !matStagingBuf || !matBuf) {
            pendingMatUpload = false;
            return;
        }
        const uint64_t matBytes = static_cast<uint64_t>(pendingMatCount) * sizeof(RtxMaterial);
        auto bToCopy = makeTransition(matBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST);
        cl->ResourceBarrier(1, &bToCopy);
        cl->CopyBufferRegion(matBuf.Get(), 0, matStagingBuf.Get(), 0, matBytes);
        auto bToSrv = makeTransition(matBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        cl->ResourceBarrier(1, &bToSrv);
        pendingMatUpload = false;
    }

    void recordPendingStaticUvPatches(ID3D12GraphicsCommandList4* cl) {
        if (pendingStaticUvPatches.empty() || !vbBuf) return;
        uint32_t totalVerts = 0u;
        for (const auto& p : pendingStaticUvPatches) totalVerts += static_cast<uint32_t>(p.verts.size());
        if (totalVerts == 0u) { pendingStaticUvPatches.clear(); return; }
        if (totalVerts > staticUvStagingCap || !staticUvStaging || !staticUvStagingPtr) {
            if (staticUvStaging && staticUvStagingPtr) { staticUvStaging->Unmap(0, nullptr); staticUvStagingPtr = nullptr; }
            staticUvStaging.Reset();
            staticUvStagingCap = std::max<uint32_t>(totalVerts * 2u, 32768u);
            if (!createUploadBuffer(nullptr, static_cast<size_t>(staticUvStagingCap) * sizeof(RtxVertex), staticUvStaging)) {
                pendingStaticUvPatches.clear();
                return;
            }
            D3D12_RANGE z = { 0, 0 };
            staticUvStaging->Map(0, &z, reinterpret_cast<void**>(&staticUvStagingPtr));
        }
        uint32_t curOff = 0u;
        for (const auto& p : pendingStaticUvPatches) {
            std::memcpy(staticUvStagingPtr + static_cast<size_t>(curOff) * sizeof(RtxVertex), p.verts.data(), p.verts.size() * sizeof(RtxVertex));
            curOff += static_cast<uint32_t>(p.verts.size());
        }
        auto bToCopy = makeTransition(vbBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST);
        cl->ResourceBarrier(1, &bToCopy);
        curOff = 0u;
        for (const auto& p : pendingStaticUvPatches) {
            copyVertexRange(cl, vbBuf.Get(), vbHigh.Get(), static_cast<uint64_t>(p.firstVert) * sizeof(RtxVertex),
                staticUvStaging.Get(), static_cast<uint64_t>(curOff) * sizeof(RtxVertex),
                static_cast<uint64_t>(p.verts.size()) * sizeof(RtxVertex)
            );
            curOff += static_cast<uint32_t>(p.verts.size());
        }
        auto bToSrv = makeTransition(vbBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        cl->ResourceBarrier(1, &bToSrv);
        pendingStaticUvPatches.clear();
    }

    void recordTlasRebuildInline(ID3D12GraphicsCommandList4* cl) {
        const bool doRefit = tlasSupportsRefit && (tlasRefitCount < 64u);
        D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_INPUTS tlasIn = {};
        tlasIn.Type = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_TYPE_TOP_LEVEL;
        tlasIn.Flags = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_ALLOW_UPDATE
                     | D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PREFER_FAST_TRACE
                     | (doRefit ? D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PERFORM_UPDATE
                                : D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_NONE);
        tlasIn.NumDescs = tlasInstanceCount;
        tlasIn.DescsLayout = D3D12_ELEMENTS_LAYOUT_ARRAY;
        tlasIn.InstanceDescs = tlasInstUpload->GetGPUVirtualAddress();

        D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_DESC tlasBuild = {};
        tlasBuild.Inputs = tlasIn;
        if (doRefit) {
            tlasBuild.SourceAccelerationStructureData = tlasBuf->GetGPUVirtualAddress();
            ++tlasRefitCount;
        } else {
            tlasSupportsRefit = true;
            tlasRefitCount = 0u;
        }
        tlasBuild.ScratchAccelerationStructureData = tlasScratch->GetGPUVirtualAddress();
        tlasBuild.DestAccelerationStructureData = tlasBuf->GetGPUVirtualAddress();
        cl->BuildRaytracingAccelerationStructure(&tlasBuild, 0, nullptr);
        auto tlasBar = makeUavBarrier(tlasBuf.Get());
        cl->ResourceBarrier(1, &tlasBar);
    }

    bool recordPendingDynRefit(ID3D12GraphicsCommandList4* cl, bool rebuildTlas = true) {
        if (!pendingDynRefit || pendingDynCount == 0u || !dynVbStaging || !dynBlasScratch || dynBlasRecords.empty()) {
            pendingDynRefit = false;
            pendingDynUvOnly = false;
            return false;
        }
        const uint64_t srcOff = static_cast<uint64_t>(pendingDynStart) * sizeof(RtxVertex);
        const uint64_t dstOff = static_cast<uint64_t>(dynVertStart + pendingDynStart) * sizeof(RtxVertex);
        const uint64_t dynBytes = static_cast<uint64_t>(pendingDynCount) * sizeof(RtxVertex);

        auto bToCopy = makeTransition(vbBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST);
        cl->ResourceBarrier(1, &bToCopy);
        ID3D12Resource* source = dynVbStaging.Get();
        if (pendingPlaybackSlot >= 0) {
            source = playbackSlots[pendingPlaybackSlot].vertices.Get();
            if (pendingPlaybackFill) {
                cl->CopyBufferRegion(source,0,dynVbStaging.Get(),0,uint64_t(dynVertCount)*sizeof(RtxVertex));
                auto ready = makeTransition(source,D3D12_RESOURCE_STATE_COPY_DEST,D3D12_RESOURCE_STATE_COPY_SOURCE);
                cl->ResourceBarrier(1,&ready);
            }
            pendingPlaybackSlot = -1;
            pendingPlaybackFill = false;
        }
        copyVertexRange(cl, vbBuf.Get(), vbHigh.Get(), dstOff, source, srcOff, dynBytes);
        auto bToSrv = makeTransition(vbBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        cl->ResourceBarrier(1, &bToSrv);

        bool didBlasRefit = false;
        if (!pendingDynUvOnly) {
            // Bounds are inclusive, global vertex indices. The staging range
            // is local to the dynamic stream and has an exclusive end.
            const uint32_t firstDirty = dynVertStart + pendingDynStart;
            for (const auto& dr : dynBlasRecords) {
                if (dr.maxVert < firstDirty || dr.minVert >= firstDirty + pendingDynCount) continue;
                didBlasRefit = true;
                D3D12_RAYTRACING_GEOMETRY_DESC gd = {};
                gd.Type = D3D12_RAYTRACING_GEOMETRY_TYPE_TRIANGLES;
                gd.Flags = dr.opaque ? D3D12_RAYTRACING_GEOMETRY_FLAG_OPAQUE : D3D12_RAYTRACING_GEOMETRY_FLAG_NONE;
                gd.Triangles.VertexBuffer.StartAddress = vbBuf->GetGPUVirtualAddress();
                gd.Triangles.VertexBuffer.StrideInBytes = sizeof(RtxVertex);
                gd.Triangles.VertexCount = dr.blasVertexCount ? dr.blasVertexCount : std::max(overlayVertStart, 1u);
                gd.Triangles.VertexFormat = DXGI_FORMAT_R32G32B32_FLOAT;
                gd.Triangles.IndexBuffer = ibBuf->GetGPUVirtualAddress() + static_cast<uint64_t>(dr.firstIndex) * sizeof(uint32_t);
                gd.Triangles.IndexCount = dr.indexCount;
                gd.Triangles.IndexFormat = DXGI_FORMAT_R32_UINT;

                D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_INPUTS inputs = {};
                inputs.Type = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_TYPE_BOTTOM_LEVEL;
                inputs.Flags = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_ALLOW_UPDATE
                             | D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PERFORM_UPDATE
                             | D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PREFER_FAST_BUILD;
                inputs.NumDescs = 1;
                inputs.DescsLayout = D3D12_ELEMENTS_LAYOUT_ARRAY;
                inputs.pGeometryDescs = &gd;

                D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_DESC refitDesc = {};
                refitDesc.Inputs = inputs;
                refitDesc.SourceAccelerationStructureData = dr.blas->GetGPUVirtualAddress();
                refitDesc.DestAccelerationStructureData = dr.blas->GetGPUVirtualAddress();
                refitDesc.ScratchAccelerationStructureData = dynBlasScratch->GetGPUVirtualAddress();
                cl->BuildRaytracingAccelerationStructure(&refitDesc, 0, nullptr);

                D3D12_RESOURCE_BARRIER uavBars[2] = {
                    makeUavBarrier(dr.blas.Get()),
                    makeUavBarrier(dynBlasScratch.Get())
                };
                cl->ResourceBarrier(2, uavBars);
            }
            if (didBlasRefit && rebuildTlas) {
                recordTlasRebuildInline(cl);
            }
        }

        pendingDynRefit = false;
        pendingDynUvOnly = false;
        pendingDynStart = pendingDynCount = 0;
        return didBlasRefit;
    }

    bool recordPendingOvRefit(ID3D12GraphicsCommandList4* cl, bool rebuildTlas = true) {
        if (!pendingOvRefit || pendingOvCount == 0u || !ovVbStaging || !ovBlasScratch || overlayBlasRecords.empty()) {
            pendingOvRefit = false;
            pendingOvUvOnly = false;
            return false;
        }
        const uint64_t srcOff = static_cast<uint64_t>(pendingOvStart) * sizeof(RtxVertex);
        const uint64_t dstOff = static_cast<uint64_t>(overlayVertStart + pendingOvStart) * sizeof(RtxVertex);
        const uint64_t ovBytes = static_cast<uint64_t>(pendingOvCount) * sizeof(RtxVertex);

        auto bToCopy = makeTransition(vbBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST);
        cl->ResourceBarrier(1, &bToCopy);
        copyVertexRange(cl, vbBuf.Get(), vbHigh.Get(), dstOff, ovVbStaging.Get(), srcOff, ovBytes);
        auto bToSrv = makeTransition(vbBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        cl->ResourceBarrier(1, &bToSrv);

        bool didBlasRefit = false;
        if (!pendingOvUvOnly) {
            for (const auto& dr : overlayBlasRecords) {
                D3D12_RAYTRACING_GEOMETRY_DESC gd = {};
                gd.Type = D3D12_RAYTRACING_GEOMETRY_TYPE_TRIANGLES;
                gd.Flags = dr.opaque ? D3D12_RAYTRACING_GEOMETRY_FLAG_OPAQUE : D3D12_RAYTRACING_GEOMETRY_FLAG_NONE;
                gd.Triangles.VertexBuffer.StartAddress = vbBuf->GetGPUVirtualAddress();
                gd.Triangles.VertexBuffer.StrideInBytes = sizeof(RtxVertex);
                gd.Triangles.VertexCount = dr.blasVertexCount ? dr.blasVertexCount : vbCapVerts;
                gd.Triangles.VertexFormat = DXGI_FORMAT_R32G32B32_FLOAT;
                gd.Triangles.IndexBuffer = ibBuf->GetGPUVirtualAddress() + static_cast<uint64_t>(dr.firstIndex) * sizeof(uint32_t);
                gd.Triangles.IndexCount = dr.indexCount;
                gd.Triangles.IndexFormat = DXGI_FORMAT_R32_UINT;

                D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_INPUTS inputs = {};
                inputs.Type = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_TYPE_BOTTOM_LEVEL;
                inputs.Flags = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_ALLOW_UPDATE
                             | D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PERFORM_UPDATE
                             | D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PREFER_FAST_BUILD;
                inputs.NumDescs = 1;
                inputs.DescsLayout = D3D12_ELEMENTS_LAYOUT_ARRAY;
                inputs.pGeometryDescs = &gd;

                D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_DESC refitDesc = {};
                refitDesc.Inputs = inputs;
                refitDesc.SourceAccelerationStructureData = dr.blas->GetGPUVirtualAddress();
                refitDesc.DestAccelerationStructureData = dr.blas->GetGPUVirtualAddress();
                refitDesc.ScratchAccelerationStructureData = ovBlasScratch->GetGPUVirtualAddress();
                cl->BuildRaytracingAccelerationStructure(&refitDesc, 0, nullptr);

                D3D12_RESOURCE_BARRIER uavBars[2] = {
                    makeUavBarrier(dr.blas.Get()),
                    makeUavBarrier(ovBlasScratch.Get())
                };
                cl->ResourceBarrier(2, uavBars);
            }
            didBlasRefit = true;
            if (rebuildTlas) {
                recordTlasRebuildInline(cl);
            }
        }

        pendingOvRefit = false;
        pendingOvUvOnly = false;
        pendingOvStart = pendingOvCount = 0;
        return didBlasRefit;
    }

    // Ultra-fast (~0.1ms) TLAS-only update when proxies move or MASH instancers animate (zero BLAS rebuild!)
    bool updateInstances(const std::vector<RtxInstanceDesc>& newInstances) {
        if (!available || !hasScene) return false;

        std::vector<D3D12_RAYTRACING_INSTANCE_DESC> allInsts = baseTlasInstances;
        std::vector<uint32_t> allFirstTris = baseTlasFirstTri;
        allInsts.insert(allInsts.end(), overlayTlasInstances.begin(), overlayTlasInstances.end());
        allFirstTris.insert(allFirstTris.end(), overlayTlasFirstTri.begin(), overlayTlasFirstTri.end());
        allInsts.reserve(allInsts.size() + newInstances.size() * 2u);
        allFirstTris.reserve(allFirstTris.size() + newInstances.size() * 2u);
        preparePickOwners(allInsts.size(), newInstances);
        for (const auto& idesc : newInstances) {
            if (idesc.meshIdx >= instMeshParts.size()) continue;
            for (const auto& part : instMeshParts[idesc.meshIdx]) {
                D3D12_RAYTRACING_INSTANCE_DESC inst = {};
                std::memcpy(&inst.Transform[0][0], idesc.transform, sizeof(float) * 12u);
                inst.InstanceID = 0;
                inst.InstanceMask = idesc.instanceMask;
                inst.InstanceContributionToHitGroupIndex = (idesc.overrideMatIdx >= 0) ? static_cast<UINT>(idesc.overrideMatIdx + 1) : 0u;
                inst.Flags = D3D12_RAYTRACING_INSTANCE_FLAG_TRIANGLE_CULL_DISABLE;
                inst.AccelerationStructure = part.blasGpuVA;
                allInsts.push_back(inst);
                allFirstTris.push_back(part.firstTri);
            }
        }
        const uint32_t prevTlasCount = tlasInstanceCount;
        if (allInsts.empty() || !stageTlasInstances(allInsts, allFirstTris, true)) return false;

        D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_INPUTS tlasIn = {};
        tlasIn.Type = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_TYPE_TOP_LEVEL;
        tlasIn.Flags = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_ALLOW_UPDATE
                     | D3D12_RAYTRACING_ACCELERATION_STRUCTURE_BUILD_FLAG_PREFER_FAST_TRACE;
        tlasIn.NumDescs = tlasInstanceCount;
        tlasIn.DescsLayout = D3D12_ELEMENTS_LAYOUT_ARRAY;
        tlasIn.InstanceDescs = tlasInstUpload->GetGPUVirtualAddress();

        D3D12_RAYTRACING_ACCELERATION_STRUCTURE_PREBUILD_INFO tlasInfo = {};
        device->GetRaytracingAccelerationStructurePrebuildInfo(&tlasIn, &tlasInfo);

        auto hpDef = makeHeapProps(D3D12_HEAP_TYPE_DEFAULT);
        bool tlasBufChanged = false;
        const uint64_t needTlasScratch = std::max(tlasInfo.ScratchDataSizeInBytes, tlasInfo.UpdateScratchDataSizeInBytes);
        if (needTlasScratch > tlasScratchCapacity || !tlasScratch) {
            waitGpu();
            tlasScratch.Reset();
            tlasScratchCapacity = std::max<uint64_t>(needTlasScratch * 2u, 4096u);
            auto rdTS = makeBufferDesc(tlasScratchCapacity, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
            if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdTS, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, nullptr, IID_PPV_ARGS(&tlasScratch)))) {
                return false;
            }
        }
        if (tlasInfo.ResultDataMaxSizeInBytes > tlasBufCapacity || !tlasBuf) {
            waitGpu();
            tlasBuf.Reset();
            tlasBufCapacity = std::max<uint64_t>(tlasInfo.ResultDataMaxSizeInBytes * 2u, 4096u);
            auto rdTR = makeBufferDesc(tlasBufCapacity, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS);
            if (FAILED(device->CreateCommittedResource(&hpDef, D3D12_HEAP_FLAG_NONE, &rdTR, D3D12_RESOURCE_STATE_RAYTRACING_ACCELERATION_STRUCTURE, nullptr, IID_PPV_ARGS(&tlasBuf)))) {
                return false;
            }
            tlasBufChanged = true;
        }

        if (tlasBufChanged) {
            D3D12_SHADER_RESOURCE_VIEW_DESC tlasSrv = {};
            tlasSrv.ViewDimension = D3D12_SRV_DIMENSION_RAYTRACING_ACCELERATION_STRUCTURE;
            tlasSrv.Shader4ComponentMapping = D3D12_DEFAULT_SHADER_4_COMPONENT_MAPPING;
            tlasSrv.RaytracingAccelerationStructure.Location = tlasBuf->GetGPUVirtualAddress();
            device->CreateShaderResourceView(nullptr, &tlasSrv, cpuHandle(kDescTlas));
            tlasSupportsRefit = false;
        } else if (tlasInstanceCount != prevTlasCount || allInsts.size() <= 512u) {
            tlasSupportsRefit = false;
        }

        // Fuse TLAS refit/rebuild into the upcoming renderFrame() GPU submit (zero extra waitGpu() stall!)
        pendingInstTlas = true;
        sampleIdx = 0;
        oidnAuxDirty = true;
        nextCpuOidnTarget = 16u;
        return true;
    }

    static uint64_t slotGlWaitValue(const SharedTexSlot* cSlot, const SharedTexSlot* dSlot, const SharedTexSlot* vSlot) {
        uint64_t w = 0ull;
        if (cSlot) w = std::max(w, cSlot->lastGlReadFenceVal.load(std::memory_order_acquire));
        if (dSlot) w = std::max(w, dSlot->lastGlReadFenceVal.load(std::memory_order_acquire));
        if (vSlot) w = std::max(w, vSlot->lastGlReadFenceVal.load(std::memory_order_acquire));
        return w;
    }

    // With two textures the previous submission can be displayed while
    // this one runs. Put the shared fence signal BEFORE current work only
    // when presenting the previous texture. Uses separate unidirectional
    // glToDxFence (wait) and interopFence (signal) so GL and DX never race.
    uint64_t submitPlayback(ID3D12CommandList* list, bool previous, uint64_t slotWaitVal) {
        if (slotWaitVal > 0ull && glToDxFence && glToDxFence->GetCompletedValue() < slotWaitVal)
            queue->Wait(glToDxFence.Get(), slotWaitVal);
        const auto done = interopFenceVal.fetch_add(1, std::memory_order_acq_rel) + 1;
        if (previous) queue->Signal(interopFence.Get(), done);
        queue->ExecuteCommandLists(1, &list);
        if (!previous) queue->Signal(interopFence.Get(), done);
        playbackComplete = 0;
        if (previous && fence && !fgInFlightFenceVal) {
            const uint64_t completed = ++fenceVal;
            if (SUCCEEDED(queue->Signal(fence.Get(),completed))) playbackComplete=completed;
        }
        return done;
    }

    bool renderFrame(
        const RtxFrameParams& params,
        const std::vector<RtxLight>& lights,
        uint32_t displayWidth,
        uint32_t displayHeight,
        uint32_t renderWidthOverride,
        uint32_t renderHeightOverride,
        const uint16_t*& outRgba16f,
        uint32_t& outColorW,
        uint32_t& outColorH,
        const float*& outDepth32f,
        uint32_t& outDepthW,
        uint32_t& outDepthH,
        const uint16_t** outVolFogRgba16f,
        uint32_t* outVolW,
        uint32_t* outVolH,
        RtxInteropFrame* outInterop = nullptr
    ) {
        if (outInterop) *outInterop = RtxInteropFrame{};
        if (outVolFogRgba16f) *outVolFogRgba16f = nullptr;
        if (outVolW) *outVolW = 0u;
        if (outVolH) *outVolH = 0u;
        dlssFg.lastGeneratedCount = 0u;
        if (!available || !hasScene || displayWidth == 0 || displayHeight == 0) return false;
        if (dx12InFlight) {
            waitGpu();
        }

        if(!params.waveMode && wave.capacity && !params.inPlayback){
            for(auto& buf : wave.buffers) buf.Reset();
            wave.capacity=0; wave.valid=false;
        }
        // Decide whether NVIDIA DLSS 4.5+ Ray Reconstruction (RR2), Super Resolution (SR), or Frame Generation (DLSS-G) is active.
        // Keep the single cached DLSS handle intact across orbit start/stop (zero extra VRAM, zero NGX stalls!).
        const bool fastOrbit = params.inInteraction && (params.orbitBoostMode >= 1u);
        const bool raytracedDofActive = (!params.camIsOrtho) && (params.dofApertureRadius > 1e-5f) && (params.dofFocusDist > 1e-4f);
        if (params.cameraViewId != lastUpscaleView) {
            lastUpscaleView = params.cameraViewId;
            dlssResetPending = true;
            sampleIdx = 0;
        }
        if (params.upscaler != selectedProvider) {
            waitGpu();
            if (selectedProvider == 1) fsr.shutdown();
            if (selectedProvider == 2) xess.shutdown();
#ifdef REATOON_HAS_DLSS
            if (selectedProvider == 0) dlss.releaseFeature();
#endif
            selectedProvider = params.upscaler;
            if (selectedProvider == 1) fsr.initialize(device.Get(), pluginDirectory);
            altTargets.releaseTargets();
            altQuality = 0;
            temporalStatus = 0;
            setTemporalInfo({});
            dlssResetPending = true;
            sampleIdx = 0;
        }
        const bool wantDlssFg = selectedProvider == 0 && params.inPlayback && (params.dlssFgMultiplier >= 2u) && dlssFg.available &&
                                displayWidth >= 64u && displayHeight >= 64u;
        uint32_t effMode = params.enableDenoise ? params.denoiseMode : 0u;
        bool useTemporalUpscale = false;
        bool useDlssRr = false;
        uint32_t width = (renderWidthOverride > 0u) ? renderWidthOverride : displayWidth;
        uint32_t height = (renderHeightOverride > 0u) ? renderHeightOverride : displayHeight;

        // When physical ray-traced Thin-Lens DOF is active, bypass pinhole temporal DLSS-RR/DLSS-SR
        // so optical bokeh converges cleanly via QMC accumulation + Intel OIDN AI denoising!
        const bool wantDlssRr = selectedProvider == 0 && (!raytracedDofActive) && (effMode == 3u) && dlss.rrAvailable && displayWidth >= 64u && displayHeight >= 64u;
        if (wantDlssRr) {
            uint32_t rrQualityMode = (params.dlssMode >= 1u && params.dlssMode <= 5u) ? params.dlssMode : 1u;
            uint32_t optW = displayWidth, optH = displayHeight;
            if (dlss.getOptimalRenderSize(displayWidth, displayHeight, rrQualityMode, true, optW, optH)) {
                if (!dlss.curIsRr || dlss.curMode != rrQualityMode ||
                    dlss.curDisplayW != displayWidth || dlss.curDisplayH != displayHeight ||
                    dlss.curRenderW != optW || dlss.curRenderH != optH) {
                    dlssResetPending = true;
                }
                if (dlss.ensureFeature(
                        device.Get(), cmdAlloc.Get(), cmdList.Get(), queue.Get(),
                        [&]() { waitGpu(); },
                        optW, optH, displayWidth, displayHeight, rrQualityMode, true)) {
                    useDlssRr = true;
                    useTemporalUpscale = true;
                    width = optW;
                    height = optH;
                    hostDisplayColorRgba16f.resize(static_cast<size_t>(displayWidth) * displayHeight * 4u);
                }
            }
        }
        if (!useDlssRr && effMode == 3u) {
            effMode = 2u;
        }
        if (selectedProvider == 0 && !raytracedDofActive && !useDlssRr && params.dlssMode >= 1u && params.dlssMode <= 5u && dlss.available &&
            displayWidth >= 64u && displayHeight >= 64u) {
            uint32_t optW = displayWidth, optH = displayHeight;
            if (dlss.getOptimalRenderSize(displayWidth, displayHeight, params.dlssMode, false, optW, optH)) {
                if (dlss.curIsRr || dlss.curMode != params.dlssMode ||
                    dlss.curDisplayW != displayWidth || dlss.curDisplayH != displayHeight ||
                    dlss.curRenderW != optW || dlss.curRenderH != optH) {
                    dlssResetPending = true;
                }
                if (dlss.ensureFeature(
                        device.Get(), cmdAlloc.Get(), cmdList.Get(), queue.Get(),
                        [&]() { waitGpu(); },
                        optW, optH, displayWidth, displayHeight, params.dlssMode, false)) {
                    useTemporalUpscale = true;
                    width = optW;
                    height = optH;
                    hostDisplayColorRgba16f.resize(static_cast<size_t>(displayWidth) * displayHeight * 4u);
                }
            }
        }

        const bool fsrOrtho = selectedProvider == 1 && params.camIsOrtho && params.dlssMode != 0;
        const bool requestAlt = selectedProvider != 0 && !fsrOrtho && !raytracedDofActive &&
            params.dlssMode >= 1 && params.dlssMode <= 5 && displayWidth >= 64 && displayHeight >= 64;
        if (requestAlt) {
            if (altQuality != params.dlssMode || altDisplayW != displayWidth || altDisplayH != displayHeight) {
                waitGpu();
                altQuality = params.dlssMode;
                altDisplayW = displayWidth;
                altDisplayH = displayHeight;
                bool ready;
                if (selectedProvider == 1) {
                    static constexpr float ratio[] = {1.f, 1.f, 1.5f, 1.7f, 2.f, 3.f};
                    altRenderW = std::max(1u, static_cast<uint32_t>(std::round(displayWidth / ratio[altQuality])));
                    altRenderH = std::max(1u, static_cast<uint32_t>(std::round(displayHeight / ratio[altQuality])));
                    ready = fsr.initialize(device.Get(), pluginDirectory) &&
                        fsr.ensureUpscale(altRenderW, altRenderH, displayWidth, displayHeight);
                    setTemporalInfo(fsr.status());
                } else {
                    ready = xess.initialize(device.Get()) &&
                        xess.configure(displayWidth, displayHeight, altQuality, altRenderW, altRenderH);
                    setTemporalInfo(xess.status());
                }
                if (ready && !altTargets.allocateTargets(device.Get(), altRenderW, altRenderH, displayWidth, displayHeight)) {
                    ready = false;
                    setTemporalInfo("Could not allocate upscaling textures");
                }
                temporalStatus = ready ? 0 : -1;
                dlssResetPending = true;
            }
            if (temporalStatus >= 0) {
                useTemporalUpscale = true;
                width = altRenderW;
                height = altRenderH;
                hostDisplayColorRgba16f.resize(static_cast<size_t>(displayWidth) * displayHeight * 4u);
            }
        } else if (selectedProvider != 0) {
            if (altQuality) dlssResetPending = true;
            altQuality = 0;
            temporalStatus = fsrOrtho ? -1 : 0;
            if (fsrOrtho) setTemporalInfo("FSR requires a perspective camera; using native rendering.");
        }
        TemporalTargets& targets = selectedProvider ? altTargets : static_cast<TemporalTargets&>(dlss);
        if (selectedProvider == 0 && !useTemporalUpscale) temporalStatus = 0;
        if (!ensureRenderTargets(width, height)) return false;

        auto nowRenderTp = std::chrono::steady_clock::now();
        float frameTimeDeltaMs = 16.67f;
        if (lastRenderTimeTp.time_since_epoch().count() > 0) {
            frameTimeDeltaMs = static_cast<float>(std::chrono::duration<double, std::milli>(nowRenderTp - lastRenderTimeTp).count());
            frameTimeDeltaMs = std::clamp(frameTimeDeltaMs, 4.0f, 100.0f);
        }
        lastRenderTimeTp = nowRenderTp;

        // Detect camera, light, sky, or mode change -> reset progressive sample accumulation.
        // Keep DLSS-RR temporal history intact across normal inInteraction transitions (no 1-spp noise flash!),
        // but reset DLSS-RR when exiting Fast Orbit Boost (where SSS/AO shading model switches back to full quality).
        const bool modeTransition = (fastOrbit != lastFastOrbit) || (params.inInteraction != lastInInteraction);
        // A reduced-resolution RR preview reconstructs detail from *distinct*
        // subpixel samples. Do not re-feed a running RGB average together with
        // the very first depth/normal guides and a zero jitter offset.
        // Preserve progressive accumulation for full-size, batch and volume paths.
        const bool temporalRr = useDlssRr && params.sppThisFrame == 1u &&
            (width < displayWidth || height < displayHeight) &&
            params.targetSamples <= 24u && !params.inPlayback &&
            params.volFogMode == 0u && !hasAnyVolumeMesh;
        const bool reconstructionChanged = (temporalRr != prevTemporalRr);
        if (reconstructionChanged) dlssResetPending = true;
        bool changed = params.forceResetAccum || (sampleIdx == 0) || modeTransition || reconstructionChanged;
        if (lastFastOrbit && !fastOrbit) {
            dlssResetPending = true;
        }
        if (!changed) {
            for (int i = 0; i < 16; ++i) {
                if (std::fabs(params.viewProj[i] - lastViewProj[i]) > 1e-4f ||
                    std::fabs(params.skyInvRot[i] - lastSkyRot[i]) > 1e-4f) {
                    changed = true;
                    break;
                }
            }
        }
        const float curVolSig[15] = {
            params.volFogDensity, params.volFogAniso, params.volFogAtten,
            params.volFogColor[0], params.volFogColor[1], params.volFogColor[2],
            params.volFogMaxDist,
            params.volFogAttenColor[0], params.volFogAttenColor[1], params.volFogAttenColor[2],
            params.volFogHeight, params.volFogAffectCam,
            params.volFogGroundPt[1], params.volFogGroundN[1], params.skyVolumeScale
        };
        const float curDofSig[6] = {
            params.dofFocusDist, params.dofApertureRadius,
            static_cast<float>(params.dofBlades), params.dofRotationRad,
            params.dofCurvature, params.dofAspectRatio
        };
        uint64_t curToonLightHash = (static_cast<uint64_t>(params.toonLightCount) << 32)
                                  ^ (static_cast<uint64_t>(params.toonEnergyConserving) << 16)
                                  ^ (static_cast<uint64_t>(params.toonCastShadows) << 8);
        {
            uint32_t sdBits = 0u;
            std::memcpy(&sdBits, &params.toonShadowDensity, 4u);
            curToonLightHash ^= static_cast<uint64_t>(sdBits) * 0x9e3779b97f4a7c15ULL;
            for (uint32_t li = 0u; li < std::min(params.toonLightCount, 4u); ++li) {
                for (int ci = 0; ci < 4; ++ci) {
                    uint32_t b1 = 0u, b2 = 0u;
                    std::memcpy(&b1, &params.toonLightDirFlags[li][ci], 4u);
                    std::memcpy(&b2, &params.toonLightColorLum[li][ci], 4u);
                    curToonLightHash ^= (static_cast<uint64_t>(b1) | (static_cast<uint64_t>(b2) << 32)) * 0xbf58476d1ce4e5b9ULL;
                    curToonLightHash = (curToonLightHash << 13) | (curToonLightHash >> 51);
                }
            }
        }
        bool volSigChanged = (params.volFogMode != lastVolFogMode);
        if (!volSigChanged && params.volFogMode != 0u) {
            for (int vi = 0; vi < 15; ++vi) {
                if (std::fabs(curVolSig[vi] - lastVolFogSig[vi]) > 1e-5f) {
                    volSigChanged = true;
                    break;
                }
            }
        }
        if (!changed) {
            if (std::fabs(params.skyIntensity - lastSkyInt) > 1e-4f ||
                std::fabs(params.skyColorTint[0] - lastSkyTint[0]) > 1e-4f ||
                std::fabs(params.skyColorTint[1] - lastSkyTint[1]) > 1e-4f ||
                std::fabs(params.skyColorTint[2] - lastSkyTint[2]) > 1e-4f ||
                params.onlyArnoldPrimary != lastOnlyArnold ||
                volSigChanged ||
                raytracedDofActive != lastDofActive ||
                curToonLightHash != lastToonLightHash ||
                lights.size() != lastLights.size()) {
                changed = true;
            }
            if (!changed && raytracedDofActive) {
                for (int di = 0; di < 6; ++di) {
                    if (std::fabs(curDofSig[di] - lastDofSig[di]) > 1e-5f) { changed = true; break; }
                }
            }
            if (!changed && !lights.empty() && std::memcmp(lights.data(), lastLights.data(), lights.size() * sizeof(RtxLight)) != 0) {
                changed = true;
            }
        }
        if (changed) {
            sampleIdx = 0;
            oidnAuxDirty = true;
            nextCpuOidnTarget = 16u;
            std::memcpy(lastViewProj, params.viewProj, sizeof(lastViewProj));
            std::memcpy(lastSkyRot, params.skyInvRot, sizeof(lastSkyRot));
            std::memcpy(lastSkyTint, params.skyColorTint, sizeof(lastSkyTint));
            lastSkyInt = params.skyIntensity;
            lastOnlyArnold = params.onlyArnoldPrimary;
            lastFastOrbit = fastOrbit;
            lastInInteraction = params.inInteraction;
            lastVolFogMode = params.volFogMode;
            std::memcpy(lastVolFogSig, curVolSig, sizeof(lastVolFogSig));
            lastDofActive = raytracedDofActive;
            std::memcpy(lastDofSig, curDofSig, sizeof(lastDofSig));
            lastToonLightHash = curToonLightHash;
            lastLights = lights;
        }
        // Advance spatiotemporal RNG/QMC seed on every moving/playback frame (sampleIdx == 0)
        // so DLSS-RR and volumetric fog temporal accumulation always integrate fresh decorrelated samples!
        if (sampleIdx == 0u || temporalRr) {
            activeTemporalSeed = temporalFrameCounter++;
        }

        // Prepare exact per-vertex & per-instance previous-frame motion-vector state BEFORE FrameCB fill!
        const bool frameHasPrevDyn = pendingDynRefit && !pendingDynUvOnly && dynLayoutRendered && hasPrevFrame &&
                                     prevDynVbBuf && dynVertCount > 0u && dynVertCount <= prevDynVbCap;
        const bool frameHasPrevOv = pendingOvRefit && !pendingOvUvOnly && ovLayoutRendered && hasPrevFrame &&
                                    prevDynVbBuf && overlayVertCount > 0u && overlayVertStart >= dynVertStart &&
                                    (overlayVertStart - dynVertStart + overlayVertCount) <= prevDynVbCap;
        bool frameHasPrevInst = false;
        uint32_t validPrevInstCount = 0u;
        if (pendingInstTlas && instLayoutRendered && hasPrevFrame && prevInstanceWorldPtr &&
            !curInstWorlds.empty() && curInstWorlds.size() == lastRenderedInstWorlds.size() &&
            curInstFirstTris == lastRenderedInstFirstTris && curInstWorlds.size() <= tlasInstCapacity) {
            std::memcpy(prevInstanceWorldPtr, lastRenderedInstWorlds.data(), curInstWorlds.size() * sizeof(float) * 12u);
            frameHasPrevInst = true;
            validPrevInstCount = static_cast<uint32_t>(curInstWorlds.size());
        }

        // Upload lights
        uint32_t lCount = static_cast<uint32_t>(std::min<size_t>(lights.size(), kMaxLights));
        if (lCount > 0) {
            std::memcpy(lightBufPtr, lights.data(), lCount * sizeof(RtxLight));
        }

        ID3D12PipelineState* activeOslPso = oslJitPso ? oslJitPso.Get() : oslPso.Get();
        const bool runOslPass = (oslBindingCount > 0u) && (activeOslPso != nullptr) && (oslRootSig != nullptr);
        // OSL, primary hits and reconstruction must all see the same ray.
        const bool dispatchOsl = runOslPass && (temporalRr || sampleIdx < 8u || !rtSlots[activeRtSlot].oslValid);
        uint32_t spp = dispatchOsl ? 1u : std::max(params.sppThisFrame, 1u);

        // Halton(2,3) sub-pixel camera jitter for single-sample interactive DLSS frames;
        // multi-spp static accumulation already jitters per-sample around pixel center!
        float jitterX = 0.0f, jitterY = 0.0f;
        // Keep counting submitted samples for the viewport idle cap. A fresh
        // RR input overwrites only this frame's guides and radiance, never
        // the reconstruction history or the host sample counter.
        const uint32_t shaderSampleIndex = temporalRr ? 0u : sampleIdx;
        if (useTemporalUpscale && shaderSampleIndex == 0u && spp == 1u) {
            uint32_t hIdx = (dlssFrameIndex % 16u) + 1u;
            jitterX = haltonSeq(hIdx, 2u) - 0.5f;
            jitterY = haltonSeq(hIdx, 3u) - 0.5f;
        }
        if (shaderSampleIndex == 0u) {
            compDepthJitterX = jitterX;
            compDepthJitterY = jitterY;
        }

        FrameCBData cb = {};
        if (params.hasInvViewProjRel) {
            std::memcpy(cb.invViewProj, params.invViewProjRel, sizeof(cb.invViewProj));
            std::memcpy(cb.camRayOrigin, params.camWorldOrigin, sizeof(cb.camRayOrigin));
        } else {
            std::memcpy(cb.invViewProj, params.invViewProj, sizeof(cb.invViewProj));
            cb.camRayOrigin[0] = 0.0f;
            cb.camRayOrigin[1] = 0.0f;
            cb.camRayOrigin[2] = 0.0f;
        }
        std::memcpy(cb.viewProj, params.viewProj, sizeof(cb.viewProj));
        std::memcpy(cb.skyInvRot, params.skyInvRot, sizeof(cb.skyInvRot));
        std::memcpy(cb.camPos, params.camPos, sizeof(cb.camPos));
        cb.width = width;
        std::memcpy(cb.skyColorTint, params.skyColorTint, sizeof(cb.skyColorTint));
        cb.height = height;
        cb.displayWidth = displayWidth;
        cb.displayHeight = displayHeight;
        cb.sampleIndex = shaderSampleIndex;
        cb.sppThisFrame = spp;
        const bool reducedRays = params.inInteraction && !params.fullPlaybackQuality;
        cb.maxBounces = fastOrbit
            ? std::clamp(params.maxBounces, 1u, 3u)
            : (reducedRays
                ? std::clamp(params.maxBounces, 1u, 3u)
                : std::clamp(params.maxBounces, 1u, 14u));
        cb.lightCount = lCount;
        cb.skyWidth = skyWidth;
        cb.skyHeight = skyHeight;
        cb.skyIntensity = params.skyIntensity;
        cb.skyTotalFlux = skyTotalFlux;
        cb.skyDiffScale = params.skyDiffScale;
        cb.skySpecScale = params.skySpecScale;
        cb.skyCameraVis = params.skyCameraVis;
        cb.onlyArnoldPrimary = params.onlyArnoldPrimary;
        cb.indirectClamp = params.indirectClamp;
        cb.maxDiffDepth = reducedRays ? std::min(params.maxDiffDepth, 1u) : params.maxDiffDepth;
        cb.maxSpecDepth = reducedRays ? std::min(params.maxSpecDepth, 1u) : params.maxSpecDepth;
        const bool volActive = (params.volFogMode != 0u) || hasAnyVolumeMesh;
        cb.useDlss = (useTemporalUpscale || wantDlssFg || params.fgUseSceneMotion || volActive) ? 1u : 0u;
        std::memcpy(cb.prevViewProj, hasPrevFrame ? prevFrameViewProj : params.viewProj, sizeof(cb.prevViewProj));
        cb.jitterOffset[0] = jitterX;
        cb.jitterOffset[1] = jitterY;
        cb.maxTransDepth = fastOrbit
            ? std::clamp(params.maxTransDepth, 0u, 3u)
            : (reducedRays
                ? std::clamp(params.maxTransDepth, 0u, 4u)
                : std::clamp(params.maxTransDepth, 0u, 12u));
        cb.maxVolumeDepth = std::clamp(params.maxVolumeDepth, 0u, 8u);
        cb.volFogMode = params.volFogMode;
        cb.volFogDensity = std::max(params.volFogDensity, 0.0f);
        cb.volFogAniso = std::clamp(params.volFogAniso, -0.95f, 0.95f);
        cb.volFogAtten = std::max(params.volFogAtten, 0.0f);
        std::memcpy(cb.volFogColor, params.volFogColor, sizeof(cb.volFogColor));
        cb.volFogMaxDist = std::max(params.volFogMaxDist, 1.0f);
        std::memcpy(cb.volFogAttenColor, params.volFogAttenColor, sizeof(cb.volFogAttenColor));
        cb.volFogHeight = std::max(params.volFogHeight, 0.0f);
        std::memcpy(cb.volFogGroundPt, params.volFogGroundPt, sizeof(cb.volFogGroundPt));
        cb.volFogAffectCam = std::clamp(params.volFogAffectCam, 0.0f, 1.0f);
        std::memcpy(cb.volFogGroundN, params.volFogGroundN, sizeof(cb.volFogGroundN));
        cb.volFogSamples = fastOrbit
            ? 1u
            : (reducedRays
                ? std::clamp(params.volFogSamples, 1u, 2u)
                : std::clamp(params.volFogSamples, 1u, 12u));
        cb.skyVolumeScale = std::max(params.skyVolumeScale, 0.0f);
        cb.lightLinkObjCount = std::min(params.lightLinkObjCount, kMaxLightLinkObjs);
        cb.lightBlockerCount = std::min(params.lightBlockerCount, kMaxLightBlockers);
        cb.sceneFlags = (hasAnyNonOpaqueOrTrans ? 1u : 0u)
                      | (reducedRays ? 2u : 0u)
                      | (fastOrbit ? 4u : 0u)
                      | (hasAnyVolumeMesh ? 8u : 0u)
                      | (frameHasPrevDyn ? 16u : 0u)
                      | (frameHasPrevOv ? 32u : 0u)
                      | (frameHasPrevInst ? 64u : 0u)
                      | (runOslPass ? 128u : 0u)
                      | (hasNonShadowCasters ? 256u : 0u);
        std::memcpy(cb.camRight, params.camRight, sizeof(cb.camRight));
        cb.dofApertureRadius = raytracedDofActive ? std::max(params.dofApertureRadius, 0.0f) : 0.0f;
        std::memcpy(cb.camUp, params.camUp, sizeof(cb.camUp));
        cb.dofFocusDist = std::max(params.dofFocusDist, std::max(params.camNear, 1e-4f) * 1.05f);
        std::memcpy(cb.camFwd, params.camFwd, sizeof(cb.camFwd));
        cb.dofBlades = std::min(params.dofBlades, 40u);
        cb.dofRotationRad = params.dofRotationRad;
        cb.dofCurvature = std::clamp(params.dofCurvature, -20.0f, 20.0f);
        cb.dofAspectRatio = std::clamp(params.dofAspectRatio, 0.1f, 10.0f);
        cb.camNear = std::max(params.camNear, 1e-4f);
        cb.toonLightCount = std::min(params.toonLightCount, 4u);
        cb.toonEnergyConserving = params.toonEnergyConserving;
        cb.toonShadowDensity = std::clamp(params.toonShadowDensity, 0.0f, 1.0f);
        cb.toonCastShadows = params.toonCastShadows;
        std::memcpy(cb.toonLightDirFlags, params.toonLightDirFlags, sizeof(cb.toonLightDirFlags));
        std::memcpy(cb.toonLightColorLum, params.toonLightColorLum, sizeof(cb.toonLightColorLum));
        cb.temporalSeed = activeTemporalSeed;
        cb.dynVertStart = dynVertStart;
        cb.overlayVertStart = overlayVertStart;
        cb.prevInstCount = validPrevInstCount;
        if (params.hasViewProjMatrices) {
            const double v02 = static_cast<double>(params.viewMatrix[0 * 4 + 2]);
            const double v12 = static_cast<double>(params.viewMatrix[1 * 4 + 2]);
            const double v22 = static_cast<double>(params.viewMatrix[2 * 4 + 2]);
            const double v32 = static_cast<double>(params.viewMatrix[3 * 4 + 2]);
            const double zEyeBias = static_cast<double>(params.camPos[0]) * v02
                                  + static_cast<double>(params.camPos[1]) * v12
                                  + static_cast<double>(params.camPos[2]) * v22 + v32;
            cb.revDepthViewCol2[0] = static_cast<float>(v02);
            cb.revDepthViewCol2[1] = static_cast<float>(v12);
            cb.revDepthViewCol2[2] = static_cast<float>(v22);
            cb.revDepthViewCol2[3] = static_cast<float>(zEyeBias);
            cb.revDepthProjCoeffs[0] = params.projMatrix[2 * 4 + 2];
            cb.revDepthProjCoeffs[1] = params.projMatrix[3 * 4 + 2];
            cb.revDepthProjCoeffs[2] = params.projMatrix[2 * 4 + 3];
            cb.revDepthProjCoeffs[3] = params.projMatrix[3 * 4 + 3];
            cb.hasRevDepthCoeffs = 1u;
        } else {
            cb.hasRevDepthCoeffs = 0u;
        }
        std::memcpy(frameCbPtr, &cb, sizeof(cb));

        uint32_t newSampleCount = sampleIdx + spp;

        // Denoiser decision (computed BEFORE cmdAlloc->Reset() so Zero-Copy shared interop slots can be prepared cleanly!)
        //   effMode 0: Off (raw path-traced diff + spec combine)
        //   effMode 1: GPU Fast (dual-channel multi-pass A-Trous on DX12 GPU)
        //   effMode 2: Hybrid (fast GPU A-Trous while dragging or < 16 spp; Intel OIDN AI on settled >= 16 spp, or >= 4 spp for GPU raytraced DOF!)
        //   effMode 3: NVIDIA DLSS 4.5+ Ray Reconstruction (unified GPU AI denoise + upscale; no A-Trous, no OIDN!)
        bool useOidn = false;
        const uint32_t minOidnSpp = raytracedDofActive ? 4u : 16u;
        if (!useDlssRr && effMode == 2u && !params.inInteraction && !params.inPlayback && newSampleCount >= minOidnSpp) {
            if (!oidnInitTried) {
                oidnInitTried = true;
                oidn.init(cachedShaderDir);
            }
            if (oidn.available) {
                if (oidn.deviceType != OidnBackend::kDevCpu) {
                    // CUDA / HIP / SYCL GPU OIDN (~3-18 ms): run on every idle frame >= minOidnSpp
                    useOidn = true;
                } else if (newSampleCount >= 16u) {
                    // CPU OIDN: run at doubling milestones (16, 32, 64, 128, 256, 512) or final target / batch
                    if (newSampleCount >= nextCpuOidnTarget || newSampleCount >= params.targetSamples || spp >= 16u) {
                        useOidn = true;
                        while (nextCpuOidnTarget <= newSampleCount) {
                            nextCpuOidnTarget *= 2u;
                        }
                    }
                }
            }
        }
        const bool dlssReset = dlssResetPending || params.forceResetAccum || !hasPrevFrame || (prevUsedOidn != useOidn) || (prevUsedRr != useDlssRr);
        const bool runGpuAtrous = (!useDlssRr) && (!raytracedDofActive) && (effMode >= 1u) && !useOidn;
        const bool copyAuxForOidn = useOidn && (raytracedDofActive || oidnAuxDirty || oidn.bufW != width || oidn.bufH != height);

        // Prepare Zero-Copy DX12 <-> OpenGL shared textures BEFORE cmdAlloc->Reset()!
        SharedTexSlot* zcColorSlot = nullptr;
        SharedTexSlot* zcDepthSlot = nullptr;
        SharedTexSlot* zcVolSlot = nullptr;
        bool wantZeroCopy = (outInterop != nullptr) && !useOidn && ensureInteropFence();
        bool wantZeroCopyFg = false;
        uint32_t zcFgSlotCount = 0u;
        if (wantZeroCopy) {
            const uint32_t zcColW = useTemporalUpscale ? displayWidth : width;
            const uint32_t zcColH = useTemporalUpscale ? displayHeight : height;
            const bool zcPingPong = params.asyncZeroCopyPingPong || params.playbackPingPong;
            zcColorSlot = ensureSharedTex(interopColorSlots, interopColorNext, zcColW, zcColH, DXGI_FORMAT_R16G16B16A16_FLOAT, zcPingPong, params.asyncHoldColorGen);
            zcDepthSlot = ensureSharedTex(interopDepthSlots, interopDepthNext, width, height, DXGI_FORMAT_R32_FLOAT, zcPingPong, params.asyncHoldDepthGen);
            if (volActive) {
                zcVolSlot = ensureSharedTex(interopVolSlots, interopVolNext, width, height, DXGI_FORMAT_R16G16B16A16_FLOAT, zcPingPong, params.asyncHoldVolGen);
            }
            if (!zcColorSlot || !zcDepthSlot || (volActive && !zcVolSlot)) {
                wantZeroCopy = false;
            }
        }
        if (wantZeroCopy && wantDlssFg) {
            const uint32_t clampedMult = static_cast<uint32_t>(std::clamp<int>(
                static_cast<int>(params.dlssFgMultiplier), 2, std::max(dlssFg.maxMultiplier, 2)));
            const uint32_t neededGen = std::min(clampedMult - 1u, kRtxFgMaxGenFrames);
            bool fgReady = fgCmdAlloc && fgCmdList && !fgInteropFailed &&
                dlssFg.ensureFeature(
                    device.Get(), hD3d12, cmdAlloc.Get(), cmdList.Get(), queue.Get(),
                    [&]() { waitGpu(); },
                    width, height, displayWidth, displayHeight);
            if (fgReady) {
                for (uint32_t gi = 0u; gi < neededGen; ++gi) {
                    if (!ensureSharedTexSingle(interopFgGenOut[gi], displayWidth, displayHeight, DXGI_FORMAT_R16G16B16A16_FLOAT, D3D12_RESOURCE_FLAG_NONE, fgInteropFailed)) {
                        fgReady = false;
                        break;
                    }
                }
            }
            if (fgReady) {
                wantZeroCopyFg = true;
                zcFgSlotCount = neededGen;
            } else {
                // Fall back to CPU readback path for Direct RTX FG
                wantZeroCopy = false;
            }
        }

        // A resize or resource rebuild can invalidate both old handles.
        const auto resident = [](const SharedTexSlot (&slots)[2], uint64_t gen) {
            return gen && (slots[0].generation == gen || slots[1].generation == gen);
        };
        const bool presentPrevious = params.playbackPingPong && params.asyncHoldColorGen &&
            wantZeroCopy && !wantZeroCopyFg && useDlssRr && zcColorSlot && zcDepthSlot &&
            zcColorSlot->generation != params.asyncHoldColorGen &&
            zcDepthSlot->generation != params.asyncHoldDepthGen &&
            resident(interopColorSlots, params.asyncHoldColorGen) &&
            resident(interopDepthSlots, params.asyncHoldDepthGen) &&
            (!params.asyncHoldVolGen || (resident(interopVolSlots, params.asyncHoldVolGen) &&
                (!zcVolSlot || zcVolSlot->generation != params.asyncHoldVolGen)));
        cmdAlloc->Reset();
        cmdList->Reset(cmdAlloc.Get(), nullptr);

        // Snapshot previous-frame dynamic/overlay vertices on GPU BEFORE refits overwrite vbBuf (~0.013ms VRAM DMA!)
        if (frameHasPrevDyn || frameHasPrevOv) {
            D3D12_RESOURCE_BARRIER bSnapIn[2] = {
                makeTransition(vbBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_SOURCE),
                makeTransition(prevDynVbBuf.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST)
            };
            cmdList->ResourceBarrier(2, bSnapIn);
            if (frameHasPrevDyn) {
                cmdList->CopyBufferRegion(
                    prevDynVbBuf.Get(), 0ull,
                    vbBuf.Get(), static_cast<uint64_t>(dynVertStart) * sizeof(RtxVertex),
                    static_cast<uint64_t>(dynVertCount) * sizeof(RtxVertex)
                );
            }
            if (frameHasPrevOv) {
                const uint64_t ovRelOff = static_cast<uint64_t>(overlayVertStart - dynVertStart) * sizeof(RtxVertex);
                cmdList->CopyBufferRegion(
                    prevDynVbBuf.Get(), ovRelOff,
                    vbBuf.Get(), static_cast<uint64_t>(overlayVertStart) * sizeof(RtxVertex),
                    static_cast<uint64_t>(overlayVertCount) * sizeof(RtxVertex)
                );
            }
            D3D12_RESOURCE_BARRIER bSnapOut[2] = {
                makeTransition(vbBuf.Get(), D3D12_RESOURCE_STATE_COPY_SOURCE, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
                makeTransition(prevDynVbBuf.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE)
            };
            cmdList->ResourceBarrier(2, bSnapOut);
        }

        // Fuse all pending material, static UV, dynamic refit, and overlay refit GPU work into THIS single GPU submit!
        if (pendingMatUpload || !pendingStaticUvPatches.empty()) {
            playbackImages.clear();
            playbackImageBytes = 0;
        }
        if (pendingDynRefit)
            playbackPose = pendingPlaybackSlot >= 0 ? playbackSlots[pendingPlaybackSlot].key : 0;
        if (pendingMatUpload) {
            recordPendingMatUpload(cmdList.Get());
        }
        if (!pendingStaticUvPatches.empty()) {
            recordPendingStaticUvPatches(cmdList.Get());
        }
        bool needTlasAfterRefit = false;
        if (pendingDynRefit) {
            needTlasAfterRefit |= recordPendingDynRefit(cmdList.Get(), false);
        }
        if (pendingOvRefit) {
            needTlasAfterRefit |= recordPendingOvRefit(cmdList.Get(), false);
        }
        if (pendingInstTlas) {
            needTlasAfterRefit = true;
            pendingInstTlas = false;
        }
        if (needTlasAfterRefit) {
            recordTlasRebuildInline(cmdList.Get());
        }

        ID3D12DescriptorHeap* heaps[] = { descHeap.Get() };
        cmdList->SetDescriptorHeaps(1, heaps);

        const uint64_t imageKey = wantZeroCopy && !wantZeroCopyFg && useDlssRr &&
            params.inPlayback && playbackPose && playbackLimit && !overlayVertCount &&
            !params.asyncZeroCopyPingPong && params.dlssFgMultiplier == 1 && !params.fgUseSceneMotion &&
            zcColorSlot && zcDepthSlot && (!volActive || zcVolSlot)
            ? params.playbackImageKey : 0;
        if (!params.inPlayback) wave.valid=false;
        if (imageKey) {
            for (const auto& image : playbackImages) {
                if (image.state != imageKey || image.pose != playbackPose ||
                    image.instances != playbackInstances || bool(image.tex[2]) != volActive) continue;
                ID3D12Resource* dst[] = {zcColorSlot->tex.Get(), zcDepthSlot->tex.Get(),
                                        volActive ? zcVolSlot->tex.Get() : nullptr};
                const UINT n = volActive ? 3 : 2;
                bool compatible = true;
                for (UINT i=0; i<n; ++i) {
                    auto a = image.tex[i]->GetDesc(), b = dst[i]->GetDesc();
                    if (a.Width != b.Width || a.Height != b.Height || a.Format != b.Format)
                        compatible = false;
                }
                if (!compatible) continue;
                for (UINT i=0; i<n; ++i) {
                    auto begin = makeTransition(dst[i],D3D12_RESOURCE_STATE_COMMON,D3D12_RESOURCE_STATE_COPY_DEST);
                    cmdList->ResourceBarrier(1,&begin);
                    cmdList->CopyResource(dst[i],image.tex[i].Get());
                    auto end = makeTransition(dst[i],D3D12_RESOURCE_STATE_COPY_DEST,D3D12_RESOURCE_STATE_COMMON);
                    cmdList->ResourceBarrier(1,&end);
                }
                if (FAILED(cmdList->Close())) return false;
                const uint64_t slotWait = slotGlWaitValue(zcColorSlot, zcDepthSlot, volActive ? zcVolSlot : nullptr);
                const auto done = submitPlayback(cmdList.Get(), presentPrevious, slotWait);
                outInterop->presentPrevious = presentPrevious;
                dx12InFlight = true;
                outInterop->valid = true;
                outInterop->color = zcColorSlot->toExport();
                outInterop->depth = zcDepthSlot->toExport();
                outInterop->hasVolFog = volActive;
                if (volActive) outInterop->volFog = zcVolSlot->toExport();
                outInterop->fenceNtHandle = interopFenceHandle;
                outInterop->fenceGen = interopFenceGen;
                outInterop->glToDxFenceNtHandle = glToDxFenceHandle;
                outInterop->glToDxFenceGen = glToDxFenceGen;
                outInterop->dx12DoneFenceVal = done;
                outInterop->depthJitterX = image.jitterX;
                outInterop->depthJitterY = image.jitterY;
                outRgba16f = nullptr;
                outColorW = displayWidth;
                outColorH = displayHeight;
                outDepth32f = nullptr;
                outDepthW = width;
                outDepthH = height;
                if (outVolFogRgba16f) *outVolFogRgba16f = nullptr;
                if (outVolW) *outVolW = volActive ? width : 0;
                if (outVolH) *outVolH = volActive ? height : 0;
                // Cached images have no live motion/history buffers. Reset
                // temporal filters before returning to real rendering.
                hasPrevFrame = lastRtxMvecValid = rtSlots[activeRtSlot].hasVolHistory = false;
                dlssResetPending = true;
                sampleIdx = 0;
                ++playbackReplays;
                return true;
            }
        }

        RtSlot& rt = rtSlots[activeRtSlot];
        uint32_t gx = (width + 7u) / 8u;
        uint32_t gy = (height + 7u) / 8u;

        // 0. Optional General GPU OSL VM Pre-Pass (evaluates arbitrary OSL bytecode + AO/Curvature probes + Dx/Dy into G-buffers)
        // Progressive inputs reuse the probe cache after eight samples. RR preview refreshes it with each jitter.
        if (runOslPass) {
            if (dispatchOsl) {
                uint32_t gyOsl = (height + 3u) / 4u;
                cmdList->SetPipelineState(activeOslPso);
                cmdList->SetComputeRootSignature(oslRootSig.Get());
                cmdList->SetComputeRootConstantBufferView(0, frameCbBuf->GetGPUVirtualAddress());
                cmdList->SetComputeRootDescriptorTable(1, gpuHandle(kDescTlas));
                cmdList->SetComputeRootDescriptorTable(2, gpuHandle(kDescInstanceFirstTri));
                cmdList->SetComputeRootDescriptorTable(3, gpuHandle(kDescOslInstrs));
                cmdList->SetComputeRootDescriptorTable(4, gpuHandle(kDescBindlessBase));
                cmdList->SetComputeRootDescriptorTable(5, gpuHandle(kDescOslUavBaseLit));
                cmdList->Dispatch(gx, gyOsl, 1);
                rt.oslValid = true;
            }

            D3D12_RESOURCE_BARRIER bOslSrv[3] = {
                makeTransition(rt.oslBaseLitTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
                makeTransition(rt.oslNormRoughTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
                makeTransition(rt.oslEmitMetalTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE)
            };
            cmdList->ResourceBarrier(3u, bOslSrv);
        }

        // 1. Dispatch DXR 1.1 Path Tracer
        cmdList->SetPipelineState(ptPso.Get());
        const bool useWave = !runOslPass && params.waveMode && params.inPlayback && spp==1 && cb.sampleIndex==0 &&
            prepareWave(width*height);
        cmdList->SetComputeRootSignature(useWave ? wave.root.Get():ptRootSig.Get());
        cmdList->SetComputeRootConstantBufferView(0, frameCbBuf->GetGPUVirtualAddress());
        cmdList->SetComputeRootDescriptorTable(1, gpuHandle(kDescTlas));
        cmdList->SetComputeRootDescriptorTable(2, gpuHandle(kDescUavAccum));
        cmdList->SetComputeRootDescriptorTable(3, gpuHandle(kDescBindlessBase));
        cmdList->SetComputeRootDescriptorTable(4, gpuHandle(kDescLightLinkMasks));

        if(useWave) dispatchWave(params,cb,lights,gx,gy);
        else {
            wave.valid=false;
            waveReuse.store(0); waveSamples.store(0);
            for(auto& count:waveQueueCounts) count.store(0);
            wave.stamps=0;
            waveStats.store(params.waveMode ? 512u:0u);
            cmdList->Dispatch(gx, gy, 1);
        }

        if (runOslPass) {
            D3D12_RESOURCE_BARRIER bOslUav[3] = {
                makeTransition(rt.oslBaseLitTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS),
                makeTransition(rt.oslNormRoughTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS),
                makeTransition(rt.oslEmitMetalTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS)
            };
            cmdList->ResourceBarrier(3u, bOslUav);
        }

        // Transition PT outputs to SRV for split diffuse/specular denoise (plus motionVecTex when volActive!)
        const bool mvAlreadySrv = volActive;
        D3D12_RESOURCE_BARRIER b1[6] = {
            makeTransition(rt.accumTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
            makeTransition(rt.accumSpecTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
            makeTransition(rt.albedoTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
            makeTransition(rt.normDepthTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
            makeTransition(rt.accumVolTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
            makeTransition(rt.motionVecTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE)
        };
        cmdList->ResourceBarrier(volActive ? 6u : 4u, b1);

        // 2A. Multi-Pass Firefly-Clamped Specular A-Trous Denoiser (GPU A-Trous path only; skipped for OIDN so AI sees raw signal!)
        const uint32_t steps[5] = { 1u, 2u, 4u, 8u, 16u };
        cmdList->SetPipelineState(denoisePso.Get());
        cmdList->SetComputeRootSignature(denoiseRootSig.Get());

        uint32_t specSrvForCombine = kDescSrvAccumSpec;
        uint32_t specPasses = 0u;
        uint32_t cbSlot = 0u;
        if (runGpuAtrous) {
            specPasses = params.inInteraction ? 1u : ((newSampleCount <= 32u) ? 4u : 3u);
            for (uint32_t p = 0; p < specPasses; ++p) {
                DenoiseCBData dcb = {};
                dcb.width = width;
                dcb.height = height;
                dcb.stepSize = steps[p];
                dcb.sampleCount = newSampleCount;
                dcb.passIndex = p | 0x100u; // bit8 (0x100) = Specular A-Trous mode!
                dcb.totalPasses = specPasses;
                dcb.phiColor = 2.0f;
                dcb.phiNormal = 64.0f;
                std::memcpy(denoiseCbPtr + cbSlot * 256u, &dcb, sizeof(dcb));

                uint32_t inSlot = (p == 0) ? kDescSrvAccumSpec : ((p & 1u) ? kDescSrvSpecPing : kDescSrvSpecPong);
                uint32_t outSlot = ((p & 1u) == 0) ? kDescUavSpecPing : kDescUavSpecPong;
                ID3D12Resource* outTex = ((p & 1u) == 0) ? rt.specPingTex.Get() : rt.specPongTex.Get();
                specSrvForCombine = ((p & 1u) == 0) ? kDescSrvSpecPing : kDescSrvSpecPong;

                cmdList->SetComputeRootConstantBufferView(0, denoiseCbBuf->GetGPUVirtualAddress() + cbSlot * 256u);
                cmdList->SetComputeRootDescriptorTable(1, gpuHandle(inSlot));
                cmdList->SetComputeRootDescriptorTable(2, gpuHandle(kDescSrvAlbedo));
                cmdList->SetComputeRootDescriptorTable(3, gpuHandle(kDescSrvNormDepth));
                cmdList->SetComputeRootDescriptorTable(4, gpuHandle(kDescSrvAccumSpec));
                cmdList->SetComputeRootDescriptorTable(5, gpuHandle(outSlot));
                cmdList->SetComputeRootDescriptorTable(6, gpuHandle(kDescSrvPrevNormDepth));
                cmdList->Dispatch(gx, gy, 1);
                ++cbSlot;

                auto trOut = makeTransition(outTex, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
                if (p + 1 < specPasses && p > 0) {
                    ID3D12Resource* nextOut = (((p + 1) & 1u) == 0) ? rt.specPingTex.Get() : rt.specPongTex.Get();
                    D3D12_RESOURCE_BARRIER tr2[2] = {
                        trOut,
                        makeTransition(nextOut, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS)
                    };
                    cmdList->ResourceBarrier(2, tr2);
                } else {
                    cmdList->ResourceBarrier(1, &trOut);
                }
            }
        }

        // 2B. Multi-Pass Edge-Preserving Diffuse A-Trous Denoiser OR 1-Pass Raw Diff+Spec Combine (for Off / OIDN input)
        uint32_t numPasses = 1u;
        if (runGpuAtrous) {
            if (params.inInteraction) numPasses = useTemporalUpscale ? 1u : 2u;
            else if (newSampleCount <= 16u) numPasses = 5u;
            else if (newSampleCount <= 64u) numPasses = 4u;
            else numPasses = 3u;
        }

        ID3D12Resource* finalColorTex = rt.pingTex.Get();
        for (uint32_t p = 0; p < numPasses; ++p) {
            DenoiseCBData dcb = {};
            dcb.width = width;
            dcb.height = height;
            dcb.stepSize = steps[p];
            dcb.sampleCount = runGpuAtrous ? newSampleCount : 0u;
            dcb.passIndex = useOidn ? 0x200u : p; // 0x200 = lightweight 3x3 firefly despike + combine for OIDN
            dcb.totalPasses = numPasses;
            dcb.phiColor = 2.0f;
            dcb.phiNormal = 64.0f;
            std::memcpy(denoiseCbPtr + cbSlot * 256u, &dcb, sizeof(dcb));

            uint32_t inSlot = (p == 0) ? kDescSrvAccum : ((p & 1u) ? kDescSrvPing : kDescSrvPong);
            uint32_t outSlot = ((p & 1u) == 0) ? kDescUavPing : kDescUavPong;
            ID3D12Resource* outTex = ((p & 1u) == 0) ? rt.pingTex.Get() : rt.pongTex.Get();
            finalColorTex = outTex;

            cmdList->SetComputeRootConstantBufferView(0, denoiseCbBuf->GetGPUVirtualAddress() + cbSlot * 256u);
            cmdList->SetComputeRootDescriptorTable(1, gpuHandle(inSlot));
            cmdList->SetComputeRootDescriptorTable(2, gpuHandle(kDescSrvAlbedo));
            cmdList->SetComputeRootDescriptorTable(3, gpuHandle(kDescSrvNormDepth));
            cmdList->SetComputeRootDescriptorTable(4, gpuHandle(specSrvForCombine));
            cmdList->SetComputeRootDescriptorTable(5, gpuHandle(outSlot));
            cmdList->SetComputeRootDescriptorTable(6, gpuHandle(kDescSrvPrevNormDepth));
            cmdList->Dispatch(gx, gy, 1);
            ++cbSlot;

            if (p + 1 < numPasses) {
                auto trOut = makeTransition(outTex, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
                ID3D12Resource* nextOut = (((p + 1) & 1u) == 0) ? rt.pingTex.Get() : rt.pongTex.Get();
                if (p > 0) {
                    D3D12_RESOURCE_BARRIER tr2[2] = {
                        trOut,
                        makeTransition(nextOut, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS)
                    };
                    cmdList->ResourceBarrier(2, tr2);
                } else {
                    cmdList->ResourceBarrier(1, &trOut);
                }
            }
        }

        // 2C. Motion-Vector-Guided Temporal Reprojection (Mode 0x380) + Depth-Aware Spatial A-Trous (Mode 0x300) for Volumetric Fog
        ID3D12Resource* finalVolTex = nullptr;
        uint32_t spatialVolPasses = 0u;
        if (volActive) {
            const bool isStochasticVol = (params.volFogMode == 1u || hasAnyVolumeMesh);
            const bool doVolDenoise = isStochasticVol && (effMode != 0u) && (newSampleCount < 64u);
            const bool useTemporalVol = isStochasticVol && (effMode != 0u) && (sampleIdx == 0u) &&
                                        rt.hasVolHistory && !dlssReset && !volSigChanged;
            spatialVolPasses = doVolDenoise
                ? (params.inInteraction ? 2u : ((newSampleCount <= 16u) ? 2u : 1u))
                : 0u;

            // Pass 0 (Mode 0x380): Temporal reprojection + 3x3 depth-aware firefly clamp -> rt.volPingTex (RGBA16F)
            DenoiseCBData tvcb = {};
            tvcb.width = width;
            tvcb.height = height;
            tvcb.stepSize = 1u;
            tvcb.sampleCount = doVolDenoise ? newSampleCount : 0u;
            tvcb.passIndex = 0x380u;
            tvcb.totalPasses = 1u + spatialVolPasses;
            tvcb.phiColor = 2.0f;
            tvcb.phiNormal = 16.0f;
            tvcb.temporalAlpha = params.inInteraction ? 0.14f : 0.20f;
            tvcb.temporalFlags = useTemporalVol ? 1u : 0u;
            std::memcpy(denoiseCbPtr + cbSlot * 256u, &tvcb, sizeof(tvcb));

            cmdList->SetComputeRootConstantBufferView(0, denoiseCbBuf->GetGPUVirtualAddress() + cbSlot * 256u);
            cmdList->SetComputeRootDescriptorTable(1, gpuHandle(kDescSrvAccumVolFog));
            cmdList->SetComputeRootDescriptorTable(2, gpuHandle(kDescSrvVolHistory));
            cmdList->SetComputeRootDescriptorTable(3, gpuHandle(kDescSrvNormDepth));
            cmdList->SetComputeRootDescriptorTable(4, gpuHandle(kDescSrvMotionVec));
            cmdList->SetComputeRootDescriptorTable(5, gpuHandle(kDescUavVolPing));
            cmdList->SetComputeRootDescriptorTable(6, gpuHandle(kDescSrvPrevNormDepth));
            cmdList->Dispatch(gx, gy, 1);
            ++cbSlot;

            // Persist pre-spatial temporally accumulated fog & current linear depth for next frame (prevents recursive spatial blur!)
            D3D12_RESOURCE_BARRIER bHistIn[4] = {
                makeTransition(rt.volPingTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE),
                makeTransition(rt.volHistoryTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST),
                makeTransition(rt.normDepthTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_SOURCE),
                makeTransition(rt.prevNormDepthTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_DEST)
            };
            cmdList->ResourceBarrier(4, bHistIn);
            cmdList->CopyResource(rt.volHistoryTex.Get(), rt.volPingTex.Get());
            cmdList->CopyResource(rt.prevNormDepthTex.Get(), rt.normDepthTex.Get());
            D3D12_RESOURCE_BARRIER bHistOut[4] = {
                makeTransition(rt.volPingTex.Get(), D3D12_RESOURCE_STATE_COPY_SOURCE,
                               (spatialVolPasses > 0u) ? D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE : D3D12_RESOURCE_STATE_UNORDERED_ACCESS),
                makeTransition(rt.volHistoryTex.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
                makeTransition(rt.normDepthTex.Get(), D3D12_RESOURCE_STATE_COPY_SOURCE, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
                makeTransition(rt.prevNormDepthTex.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE)
            };
            cmdList->ResourceBarrier(4, bHistOut);
            rt.hasVolHistory = true;
            finalVolTex = rt.volPingTex.Get();

            // Spatial Depth-Aware A-Trous passes (step 1, 2) reading from temporally stabilized volPingTex!
            const uint32_t vSteps[3] = { 1u, 2u, 4u };
            for (uint32_t sp = 0; sp < spatialVolPasses; ++sp) {
                DenoiseCBData vcb = {};
                vcb.width = width;
                vcb.height = height;
                vcb.stepSize = vSteps[sp];
                vcb.sampleCount = newSampleCount;
                vcb.passIndex = 0x300u | (sp + 1u); // pass 0 firefly clamp already done in Mode 0x380!
                vcb.totalPasses = spatialVolPasses;
                vcb.phiColor = 2.0f;
                vcb.phiNormal = 16.0f;
                std::memcpy(denoiseCbPtr + cbSlot * 256u, &vcb, sizeof(vcb));

                uint32_t inSlot = ((sp & 1u) == 0u) ? kDescSrvVolPing : kDescSrvVolPong;
                uint32_t outSlot = ((sp & 1u) == 0u) ? kDescUavVolPong : kDescUavVolPing;
                ID3D12Resource* outTex = ((sp & 1u) == 0u) ? rt.volPongTex.Get() : rt.volPingTex.Get();
                finalVolTex = outTex;

                cmdList->SetComputeRootConstantBufferView(0, denoiseCbBuf->GetGPUVirtualAddress() + cbSlot * 256u);
                cmdList->SetComputeRootDescriptorTable(1, gpuHandle(inSlot));
                cmdList->SetComputeRootDescriptorTable(2, gpuHandle(kDescSrvAlbedo));
                cmdList->SetComputeRootDescriptorTable(3, gpuHandle(kDescSrvNormDepth));
                cmdList->SetComputeRootDescriptorTable(4, gpuHandle(specSrvForCombine));
                cmdList->SetComputeRootDescriptorTable(5, gpuHandle(outSlot));
                cmdList->SetComputeRootDescriptorTable(6, gpuHandle(kDescSrvPrevNormDepth));
                cmdList->Dispatch(gx, gy, 1);
                ++cbSlot;

                if (sp + 1u < spatialVolPasses) {
                    ID3D12Resource* nextOut = (((sp + 1u) & 1u) == 0u) ? rt.volPongTex.Get() : rt.volPingTex.Get();
                    D3D12_RESOURCE_BARRIER tr2[2] = {
                        makeTransition(outTex, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
                        makeTransition(nextOut, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS)
                    };
                    cmdList->ResourceBarrier(2, tr2);
                }
            }
        }

        const uint16_t* directVolPtr = nullptr;

        auto copyTexToRb = [&](ID3D12Resource* srcTex, ID3D12Resource* dstRb, DXGI_FORMAT fmt, uint32_t cw, uint32_t ch, uint32_t rowPitch) {
            D3D12_TEXTURE_COPY_LOCATION src = {};
            src.pResource = srcTex;
            src.Type = D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX;
            D3D12_TEXTURE_COPY_LOCATION dst = {};
            dst.pResource = dstRb;
            dst.Type = D3D12_TEXTURE_COPY_TYPE_PLACED_FOOTPRINT;
            dst.PlacedFootprint.Footprint.Format = fmt;
            dst.PlacedFootprint.Footprint.Width = cw;
            dst.PlacedFootprint.Footprint.Height = ch;
            dst.PlacedFootprint.Footprint.Depth = 1;
            dst.PlacedFootprint.Footprint.RowPitch = rowPitch;
            cmdList->CopyTextureRegion(&dst, 0, 0, 0, &src, nullptr);
        };

        auto unpackReadback = [&](ID3D12Resource* rb, uint32_t rh, uint32_t rowPitch, size_t tightRow, void* dstPtr) -> bool {
            uint8_t* mapped = nullptr;
            D3D12_RANGE rdRange = { 0, static_cast<SIZE_T>(rowPitch) * rh };
            if (FAILED(rb->Map(0, &rdRange, reinterpret_cast<void**>(&mapped)))) return false;
            uint8_t* dst = reinterpret_cast<uint8_t*>(dstPtr);
            if (static_cast<size_t>(rowPitch) == tightRow) {
                std::memcpy(dst, mapped, tightRow * rh);
            } else {
                for (uint32_t y = 0; y < rh; ++y) {
                    std::memcpy(dst + y * tightRow, mapped + static_cast<size_t>(y) * rowPitch, tightRow);
                }
            }
            D3D12_RANGE wrRange = { 0, 0 };
            rb->Unmap(0, &wrRange);
            return true;
        };

        auto patchDisplayAlpha = [&]() {
            if (displayWidth == width && displayHeight == height) {
                const uint16_t* src = hostColorRgba16f.data();
                uint16_t* dst = hostDisplayColorRgba16f.data();
                const size_t total = static_cast<size_t>(displayWidth) * displayHeight;
                for (size_t i = 0; i < total; ++i) dst[i * 4u + 3u] = src[i * 4u + 3u];
                return;
            }
            const uint32_t stepX = (width << 16) / std::max(displayWidth, 1u);
            const uint32_t stepY = (height << 16) / std::max(displayHeight, 1u);
            const uint32_t maxSx = width - 1u;
            const uint32_t maxSy = height - 1u;
            uint32_t accY = stepY >> 1;
            for (uint32_t y = 0; y < displayHeight; ++y, accY += stepY) {
                const uint32_t sy = std::min(accY >> 16, maxSy);
                const uint16_t* srcRow = hostColorRgba16f.data() + static_cast<size_t>(sy) * width * 4u;
                uint16_t* dstRow = hostDisplayColorRgba16f.data() + static_cast<size_t>(y) * displayWidth * 4u;
                uint32_t accX = stepX >> 1;
                for (uint32_t x = 0; x < displayWidth; ++x, accX += stepX) {
                    const uint32_t sx = std::min(accX >> 16, maxSx);
                    dstRow[x * 4u + 3u] = srcRow[sx * 4u + 3u];
                }
            }
        };

        auto evaluateSr = [&](ID3D12Resource* input, float sampleJitterX, float sampleJitterY) {
            bool ok = false;
            if (selectedProvider == 1) {
                FsrFrame frame;
                frame.jitterX = -sampleJitterX;
                frame.jitterY = -sampleJitterY;
                frame.deltaMs = frameTimeDeltaMs;
                frame.nearPlane = params.camNear;
                frame.farPlane = params.camFar;
                frame.verticalFov = params.camFovY;
                std::copy_n(params.camPos, 3, frame.cameraPosition);
                std::copy_n(params.camRight, 3, frame.cameraRight);
                std::copy_n(params.camUp, 3, frame.cameraUp);
                std::copy_n(params.camFwd, 3, frame.cameraForward);
                frame.reset = dlssReset || params.dlssFgReset;
                ok = fsr.upscale(cmdList.Get(), input, rt.ndcDepthTex.Get(), rt.motionVecTex.Get(), targets.outTex.Get(), frame);
                setTemporalInfo(fsr.status());
            } else if (selectedProvider == 2) {
                ok = xess.execute(cmdList.Get(), input, rt.motionVecTex.Get(), rt.ndcDepthTex.Get(), targets.outTex.Get(),
                                  sampleJitterX, sampleJitterY, dlssReset || params.dlssFgReset);
                setTemporalInfo(xess.status());
            } else {
                ok = dlss.evaluate(cmdList.Get(), input, rt.ndcDepthTex.Get(), rt.motionVecTex.Get(),
                                   width, height, -sampleJitterX, -sampleJitterY, dlssReset);
            }
            temporalStatus = ok ? 1 : -1;
            return ok;
        };

        bool dlssOutputReady = false;
        bool zeroCopyDispatched = false;
        const uint16_t* directColorPtr = nullptr;
        const float* directDepthPtr = nullptr;

        if (useTemporalUpscale && !useOidn) {
            // Fast single-submit GPU path:
            //   - DLSS-RR: Path Tracer -> 1-pass raw combine -> DLSS 4.5+ Ray Reconstruction (RR2) -> Zero-Copy Interop / Readback!
            //   - DLSS-SR: Path Tracer -> GPU A-Trous -> DLSS 4.5+ Super Resolution (K/L/M) -> Zero-Copy Interop / Readback!
            std::vector<D3D12_RESOURCE_BARRIER> bDlssIn;
            bDlssIn.push_back(makeTransition(finalColorTex, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE));
            bDlssIn.push_back(makeTransition(rt.ndcDepthTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE));
            if (!mvAlreadySrv) {
                bDlssIn.push_back(makeTransition(rt.motionVecTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE));
            }
            if (useDlssRr) {
                bDlssIn.push_back(makeTransition(rt.rrDiffAlbedoTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE));
                bDlssIn.push_back(makeTransition(rt.rrSpecAlbedoTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE));
                bDlssIn.push_back(makeTransition(rt.rrNormRoughTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE));
                bDlssIn.push_back(makeTransition(rt.rrSpecHitDistTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE));
            }
            cmdList->ResourceBarrier(static_cast<UINT>(bDlssIn.size()), bDlssIn.data());

            bool dlssOk = false;
            if (useDlssRr) {
                const float* pViewMtx = params.hasViewProjMatrices ? params.viewMatrix : nullptr;
                const float* pProjMtx = params.hasViewProjMatrices ? params.projMatrix : nullptr;
                dlssOk = dlss.evaluateRr(
                    cmdList.Get(),
                    finalColorTex,
                    rt.rrDiffAlbedoTex.Get(),
                    rt.rrSpecAlbedoTex.Get(),
                    rt.rrNormRoughTex.Get(),
                    rt.rrSpecHitDistTex.Get(),
                    rt.ndcDepthTex.Get(),
                    rt.motionVecTex.Get(),
                    pViewMtx,
                    pProjMtx,
                    width, height,
                    -jitterX, -jitterY,
                    frameTimeDeltaMs,
                    dlssReset
                );
                temporalStatus = dlssOk ? 1 : -1;
            } else {
                dlssOk = evaluateSr(finalColorTex, jitterX, jitterY);
            }

            // RtxCompositePass derives exact hit/sky/miss state from compDepthTex ([0..1]=geom, 2.0=sky, 3.0=miss),
            // eliminating both the extra CPU patchDisplayAlpha loop and any far-distance depth sentinel collision!
            const bool needCpuAlphaPatch = false;
            const bool doZeroCopyNow = wantZeroCopy && dlssOk && zcColorSlot && zcDepthSlot &&
                                       zcColorSlot->w == displayWidth && zcColorSlot->h == displayHeight;

            std::vector<D3D12_RESOURCE_BARRIER> bCopyIn;
            bCopyIn.push_back(makeTransition(rt.compDepthTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE));
            if (dlssOk) {
                bCopyIn.push_back(makeTransition(targets.outTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE));
                if (needCpuAlphaPatch) {
                    bCopyIn.push_back(makeTransition(finalColorTex, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_SOURCE));
                }
            } else {
                bCopyIn.push_back(makeTransition(finalColorTex, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_SOURCE));
            }
            if (volActive && finalVolTex) {
                bCopyIn.push_back(makeTransition(finalVolTex, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE));
            }
            if (doZeroCopyNow) {
                bCopyIn.push_back(makeTransition(zcColorSlot->tex.Get(), D3D12_RESOURCE_STATE_COMMON, D3D12_RESOURCE_STATE_COPY_DEST));
                bCopyIn.push_back(makeTransition(zcDepthSlot->tex.Get(), D3D12_RESOURCE_STATE_COMMON, D3D12_RESOURCE_STATE_COPY_DEST));
                if (volActive && finalVolTex && zcVolSlot) {
                    bCopyIn.push_back(makeTransition(zcVolSlot->tex.Get(), D3D12_RESOURCE_STATE_COMMON, D3D12_RESOURCE_STATE_COPY_DEST));
                }
            }
            cmdList->ResourceBarrier(static_cast<UINT>(bCopyIn.size()), bCopyIn.data());

            if (doZeroCopyNow) {
                savePlaybackImage(imageKey,compDepthJitterX,compDepthJitterY,targets.outTex.Get(),
                                  rt.compDepthTex.Get(),volActive ? finalVolTex : nullptr);
                cmdList->CopyResource(zcColorSlot->tex.Get(), targets.outTex.Get());
                cmdList->CopyResource(zcDepthSlot->tex.Get(), rt.compDepthTex.Get());
                if (volActive && finalVolTex && zcVolSlot) {
                    cmdList->CopyResource(zcVolSlot->tex.Get(), finalVolTex);
                }
            } else {
                copyTexToRb(rt.compDepthTex.Get(), rt.depthReadback.Get(), DXGI_FORMAT_R32_FLOAT, width, height, rt.depthRowPitch);
                if (dlssOk) {
                    copyTexToRb(targets.outTex.Get(), targets.outReadback.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT, displayWidth, displayHeight, targets.outRowPitch);
                    if (needCpuAlphaPatch) {
                        copyTexToRb(finalColorTex, rt.colorReadback.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT, width, height, rt.colorRowPitch);
                    }
                } else {
                    copyTexToRb(finalColorTex, rt.colorReadback.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT, width, height, rt.colorRowPitch);
                }
                if (volActive && finalVolTex) {
                    copyTexToRb(finalVolTex, rt.volReadback.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT, width, height, rt.colorRowPitch);
                }
            }

            std::vector<D3D12_RESOURCE_BARRIER> bRestore;
            bRestore.push_back(makeTransition(rt.accumTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            bRestore.push_back(makeTransition(rt.accumSpecTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            bRestore.push_back(makeTransition(rt.albedoTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            bRestore.push_back(makeTransition(rt.normDepthTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            bRestore.push_back(makeTransition(rt.ndcDepthTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            bRestore.push_back(makeTransition(rt.compDepthTex.Get(), D3D12_RESOURCE_STATE_COPY_SOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            bRestore.push_back(makeTransition(rt.motionVecTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            if (volActive) {
                bRestore.push_back(makeTransition(rt.accumVolTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                if (finalVolTex) {
                    bRestore.push_back(makeTransition(finalVolTex, D3D12_RESOURCE_STATE_COPY_SOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                }
                if (spatialVolPasses > 0u) {
                    ID3D12Resource* otherVol = (finalVolTex == rt.volPingTex.Get()) ? rt.volPongTex.Get() : rt.volPingTex.Get();
                    bRestore.push_back(makeTransition(otherVol, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                }
            }
            if (useDlssRr) {
                bRestore.push_back(makeTransition(rt.rrDiffAlbedoTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                bRestore.push_back(makeTransition(rt.rrSpecAlbedoTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                bRestore.push_back(makeTransition(rt.rrNormRoughTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                bRestore.push_back(makeTransition(rt.rrSpecHitDistTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            }
            bool copiedFinal = (!dlssOk) || needCpuAlphaPatch;
            bRestore.push_back(makeTransition(finalColorTex, copiedFinal ? D3D12_RESOURCE_STATE_COPY_SOURCE : D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            if (dlssOk) {
                bRestore.push_back(makeTransition(targets.outTex.Get(), D3D12_RESOURCE_STATE_COPY_SOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            }
            if (doZeroCopyNow) {
                bRestore.push_back(makeTransition(zcColorSlot->tex.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_COMMON));
                bRestore.push_back(makeTransition(zcDepthSlot->tex.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_COMMON));
                if (volActive && finalVolTex && zcVolSlot) {
                    bRestore.push_back(makeTransition(zcVolSlot->tex.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_COMMON));
                }
            }
            if (numPasses > 1u) {
                ID3D12Resource* other = (finalColorTex == rt.pingTex.Get()) ? rt.pongTex.Get() : rt.pingTex.Get();
                bRestore.push_back(makeTransition(other, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            }
            if (specPasses > 0u) {
                bRestore.push_back(makeTransition(rt.specPingTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                if (specPasses > 1u) {
                    bRestore.push_back(makeTransition(rt.specPongTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                }
            }
            cmdList->ResourceBarrier(static_cast<UINT>(bRestore.size()), bRestore.data());

            cmdList->Close();
            ID3D12CommandList* lists[] = { cmdList.Get() };
            if (doZeroCopyNow) {
                const uint64_t slotWait = slotGlWaitValue(zcColorSlot, zcDepthSlot, (volActive && finalVolTex) ? zcVolSlot : nullptr);
                uint64_t dxDone = 0;
                if (wantZeroCopyFg) {
                    const uint64_t fgWait = std::max(slotWait, pendingGlInteropFenceVal.load(std::memory_order_acquire));
                    if (fgWait > 0ull && glToDxFence && glToDxFence->GetCompletedValue() < fgWait) {
                        queue->Wait(glToDxFence.Get(), fgWait);
                    }
                    queue->ExecuteCommandLists(1,lists);
                } else {
                    dxDone = submitPlayback(cmdList.Get(), presentPrevious, slotWait);
                    outInterop->presentPrevious = presentPrevious;
                }
                dx12InFlight = true;
                dlssOutputReady = true;
                zeroCopyDispatched = true;
                outInterop->valid = true;
                outInterop->color = zcColorSlot->toExport();
                outInterop->depth = zcDepthSlot->toExport();
                outInterop->hasVolFog = (volActive && finalVolTex && zcVolSlot);
                if (outInterop->hasVolFog) outInterop->volFog = zcVolSlot->toExport();
                outInterop->fenceNtHandle = interopFenceHandle;
                outInterop->fenceGen = interopFenceGen;
                outInterop->glToDxFenceNtHandle = glToDxFenceHandle;
                outInterop->glToDxFenceGen = glToDxFenceGen;
                outInterop->dx12DoneFenceVal = dxDone;
                outInterop->depthJitterX = compDepthJitterX;
                outInterop->depthJitterY = compDepthJitterY;
            } else {
                queue->ExecuteCommandLists(1, lists);
                waitGpu();

                if (rt.depthReadbackPtr && static_cast<size_t>(rt.depthRowPitch) == static_cast<size_t>(width) * 4u) {
                    directDepthPtr = reinterpret_cast<const float*>(rt.depthReadbackPtr);
                } else {
                    if (!unpackReadback(rt.depthReadback.Get(), height, rt.depthRowPitch, static_cast<size_t>(width) * 4u, hostDepth32f.data())) return false;
                }
                if (volActive) {
                    if (rt.volReadbackPtr && static_cast<size_t>(rt.colorRowPitch) == static_cast<size_t>(width) * 8u) {
                        directVolPtr = reinterpret_cast<const uint16_t*>(rt.volReadbackPtr);
                    } else {
                        if (!unpackReadback(rt.volReadback.Get(), height, rt.colorRowPitch, static_cast<size_t>(width) * 8u, hostVolFogRgba16f.data())) return false;
                    }
                }
                if (dlssOk) {
                    if (!needCpuAlphaPatch && targets.outReadbackPtr && static_cast<size_t>(targets.outRowPitch) == static_cast<size_t>(displayWidth) * 8u) {
                        directColorPtr = reinterpret_cast<const uint16_t*>(targets.outReadbackPtr);
                    } else {
                        if (!unpackReadback(targets.outReadback.Get(), displayHeight, targets.outRowPitch, static_cast<size_t>(displayWidth) * 8u, hostDisplayColorRgba16f.data())) return false;
                        if (needCpuAlphaPatch) {
                            if (unpackReadback(rt.colorReadback.Get(), height, rt.colorRowPitch, static_cast<size_t>(width) * 8u, hostColorRgba16f.data())) {
                                patchDisplayAlpha();
                            }
                        }
                    }
                    dlssOutputReady = true;
                } else {
                    if (rt.colorReadbackPtr && static_cast<size_t>(rt.colorRowPitch) == static_cast<size_t>(width) * 8u) {
                        directColorPtr = reinterpret_cast<const uint16_t*>(rt.colorReadbackPtr);
                    } else {
                        if (!unpackReadback(rt.colorReadback.Get(), height, rt.colorRowPitch, static_cast<size_t>(width) * 8u, hostColorRgba16f.data())) return false;
                    }
                }
            }
        } else {
            // 3. Copy final RGBA16F color & R32F composite depth (Zero-Copy Interop when !useOidn & !useTemporalUpscale, else Readback)
            const bool doZeroCopyNow = wantZeroCopy && !useOidn && !useTemporalUpscale && zcColorSlot && zcDepthSlot &&
                                       zcColorSlot->w == width && zcColorSlot->h == height;

            std::vector<D3D12_RESOURCE_BARRIER> bCopyIn;
            bCopyIn.push_back(makeTransition(finalColorTex, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE));
            bCopyIn.push_back(makeTransition(rt.compDepthTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE));
            if (volActive && finalVolTex) {
                bCopyIn.push_back(makeTransition(finalVolTex, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE));
            }
            if (!doZeroCopyNow && copyAuxForOidn) {
                bCopyIn.push_back(makeTransition(rt.albedoTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_SOURCE));
                bCopyIn.push_back(makeTransition(rt.normDepthTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COPY_SOURCE));
            }
            if (doZeroCopyNow) {
                bCopyIn.push_back(makeTransition(zcColorSlot->tex.Get(), D3D12_RESOURCE_STATE_COMMON, D3D12_RESOURCE_STATE_COPY_DEST));
                bCopyIn.push_back(makeTransition(zcDepthSlot->tex.Get(), D3D12_RESOURCE_STATE_COMMON, D3D12_RESOURCE_STATE_COPY_DEST));
                if (volActive && finalVolTex && zcVolSlot) {
                    bCopyIn.push_back(makeTransition(zcVolSlot->tex.Get(), D3D12_RESOURCE_STATE_COMMON, D3D12_RESOURCE_STATE_COPY_DEST));
                }
            }
            cmdList->ResourceBarrier(static_cast<UINT>(bCopyIn.size()), bCopyIn.data());

            if (doZeroCopyNow) {
                cmdList->CopyResource(zcColorSlot->tex.Get(), finalColorTex);
                cmdList->CopyResource(zcDepthSlot->tex.Get(), rt.compDepthTex.Get());
                if (volActive && finalVolTex && zcVolSlot) {
                    cmdList->CopyResource(zcVolSlot->tex.Get(), finalVolTex);
                }
            } else {
                copyTexToRb(finalColorTex, rt.colorReadback.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT, width, height, rt.colorRowPitch);
                copyTexToRb(rt.compDepthTex.Get(), rt.depthReadback.Get(), DXGI_FORMAT_R32_FLOAT, width, height, rt.depthRowPitch);
                if (volActive && finalVolTex) {
                    copyTexToRb(finalVolTex, rt.volReadback.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT, width, height, rt.colorRowPitch);
                }
                if (copyAuxForOidn) {
                    copyTexToRb(rt.albedoTex.Get(), rt.albedoReadback.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT, width, height, rt.colorRowPitch);
                    copyTexToRb(rt.normDepthTex.Get(), rt.normDepthReadback.Get(), DXGI_FORMAT_R32G32B32A32_FLOAT, width, height, rt.normDepthRowPitch);
                }
            }

            // Restore all RT states back to UNORDERED_ACCESS for next frame
            std::vector<D3D12_RESOURCE_BARRIER> bRestore;
            bRestore.push_back(makeTransition(rt.accumTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            bRestore.push_back(makeTransition(rt.accumSpecTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            bRestore.push_back(makeTransition(rt.albedoTex.Get(), (!doZeroCopyNow && copyAuxForOidn) ? D3D12_RESOURCE_STATE_COPY_SOURCE : D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            bRestore.push_back(makeTransition(rt.normDepthTex.Get(), (!doZeroCopyNow && copyAuxForOidn) ? D3D12_RESOURCE_STATE_COPY_SOURCE : D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            bRestore.push_back(makeTransition(finalColorTex, D3D12_RESOURCE_STATE_COPY_SOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            bRestore.push_back(makeTransition(rt.compDepthTex.Get(), D3D12_RESOURCE_STATE_COPY_SOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            if (mvAlreadySrv) {
                bRestore.push_back(makeTransition(rt.motionVecTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            }
            if (volActive) {
                bRestore.push_back(makeTransition(rt.accumVolTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                if (finalVolTex) {
                    bRestore.push_back(makeTransition(finalVolTex, D3D12_RESOURCE_STATE_COPY_SOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                }
                if (spatialVolPasses > 0u) {
                    ID3D12Resource* otherVol = (finalVolTex == rt.volPingTex.Get()) ? rt.volPongTex.Get() : rt.volPingTex.Get();
                    bRestore.push_back(makeTransition(otherVol, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                }
            }
            if (doZeroCopyNow) {
                bRestore.push_back(makeTransition(zcColorSlot->tex.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_COMMON));
                bRestore.push_back(makeTransition(zcDepthSlot->tex.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_COMMON));
                if (volActive && finalVolTex && zcVolSlot) {
                    bRestore.push_back(makeTransition(zcVolSlot->tex.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_COMMON));
                }
            }
            if (numPasses > 1u) {
                ID3D12Resource* other = (finalColorTex == rt.pingTex.Get()) ? rt.pongTex.Get() : rt.pingTex.Get();
                bRestore.push_back(makeTransition(other, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
            }
            if (specPasses > 0u) {
                bRestore.push_back(makeTransition(rt.specPingTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                if (specPasses > 1u) {
                    bRestore.push_back(makeTransition(rt.specPongTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                }
            }
            cmdList->ResourceBarrier(static_cast<UINT>(bRestore.size()), bRestore.data());

            cmdList->Close();
            ID3D12CommandList* lists[] = { cmdList.Get() };
            if (doZeroCopyNow) {
                const uint64_t slotWait = slotGlWaitValue(zcColorSlot, zcDepthSlot, (volActive && finalVolTex) ? zcVolSlot : nullptr);
                const uint64_t glWaitVal = wantZeroCopyFg
                    ? std::max(slotWait, pendingGlInteropFenceVal.load(std::memory_order_acquire))
                    : slotWait;
                if (glWaitVal > 0ull && glToDxFence && glToDxFence->GetCompletedValue() < glWaitVal) {
                    queue->Wait(glToDxFence.Get(), glWaitVal);
                }
                queue->ExecuteCommandLists(1, lists);
                uint64_t dxDone = 0ull;
                if (!wantZeroCopyFg) {
                    dxDone = interopFenceVal.fetch_add(1, std::memory_order_acq_rel) + 1;
                    queue->Signal(interopFence.Get(), dxDone);
                }
                dx12InFlight = true;
                zeroCopyDispatched = true;
                outInterop->valid = true;
                outInterop->color = zcColorSlot->toExport();
                outInterop->depth = zcDepthSlot->toExport();
                outInterop->hasVolFog = (volActive && finalVolTex && zcVolSlot);
                if (outInterop->hasVolFog) outInterop->volFog = zcVolSlot->toExport();
                outInterop->fenceNtHandle = interopFenceHandle;
                outInterop->fenceGen = interopFenceGen;
                outInterop->glToDxFenceNtHandle = glToDxFenceHandle;
                outInterop->glToDxFenceGen = glToDxFenceGen;
                outInterop->dx12DoneFenceVal = dxDone;
                outInterop->depthJitterX = compDepthJitterX;
                outInterop->depthJitterY = compDepthJitterY;
            } else {
                queue->ExecuteCommandLists(1, lists);
                waitGpu();

                if (!useOidn && !useTemporalUpscale && rt.colorReadbackPtr && static_cast<size_t>(rt.colorRowPitch) == static_cast<size_t>(width) * 8u) {
                    directColorPtr = reinterpret_cast<const uint16_t*>(rt.colorReadbackPtr);
                } else {
                    if (!unpackReadback(rt.colorReadback.Get(), height, rt.colorRowPitch, static_cast<size_t>(width) * 8u, hostColorRgba16f.data())) return false;
                }
                if (rt.depthReadbackPtr && static_cast<size_t>(rt.depthRowPitch) == static_cast<size_t>(width) * 4u) {
                    directDepthPtr = reinterpret_cast<const float*>(rt.depthReadbackPtr);
                } else {
                    if (!unpackReadback(rt.depthReadback.Get(), height, rt.depthRowPitch, static_cast<size_t>(width) * 4u, hostDepth32f.data())) return false;
                }
                if (volActive) {
                    if (rt.volReadbackPtr && static_cast<size_t>(rt.colorRowPitch) == static_cast<size_t>(width) * 8u) {
                        directVolPtr = reinterpret_cast<const uint16_t*>(rt.volReadbackPtr);
                    } else {
                        if (!unpackReadback(rt.volReadback.Get(), height, rt.colorRowPitch, static_cast<size_t>(width) * 8u, hostVolFogRgba16f.data())) return false;
                    }
                }
            }

            // 4. Hybrid AI Denoise (Intel OIDN 2.x CUDA/CPU in-place on RGBA16F at render res, preserving exact hitAlpha!)
            if (useOidn) {
                if (copyAuxForOidn) {
                    unpackReadback(rt.albedoReadback.Get(), height, rt.colorRowPitch, static_cast<size_t>(width) * 8u, hostAlbedoRgba16f.data());
                    unpackReadback(rt.normDepthReadback.Get(), height, rt.normDepthRowPitch, static_cast<size_t>(width) * 16u, hostNormDepthRgba32f.data());
                }
                int oidnQual = (newSampleCount <= 24u) ? OidnBackend::kQualityBalanced : OidnBackend::kQualityHigh;
                if (oidn.ensureFilter(width, height, oidnQual)) {
                    if (copyAuxForOidn) {
                        oidn.uploadAux(hostAlbedoRgba16f.data(), hostNormDepthRgba32f.data(), width, height);
                        oidnAuxDirty = false;
                    }
                    oidn.executeInPlace(hostColorRgba16f.data(), width, height);
                }
            }

            // 5. Settled OIDN -> DLSS 4.5+ Super Resolution (2nd-Gen Transformer AI Upscale to 100% Display Resolution!)
            if (useTemporalUpscale && targets.inUploadPtr) {
                const size_t tightRow = static_cast<size_t>(width) * 8u;
                const uint8_t* srcBytes = reinterpret_cast<const uint8_t*>(hostColorRgba16f.data());
                for (uint32_t y = 0; y < height; ++y) {
                    std::memcpy(targets.inUploadPtr + static_cast<size_t>(y) * targets.inUploadPitch, srcBytes + y * tightRow, tightRow);
                }

                cmdAlloc->Reset();
                cmdList->Reset(cmdAlloc.Get(), nullptr);

                auto bUp = makeTransition(rt.pingTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_DEST);
                cmdList->ResourceBarrier(1, &bUp);

                D3D12_TEXTURE_COPY_LOCATION dstLoc = {};
                dstLoc.pResource = rt.pingTex.Get();
                dstLoc.Type = D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX;
                D3D12_TEXTURE_COPY_LOCATION srcLoc = {};
                srcLoc.pResource = targets.inUploadBuf.Get();
                srcLoc.Type = D3D12_TEXTURE_COPY_TYPE_PLACED_FOOTPRINT;
                srcLoc.PlacedFootprint.Footprint.Format = DXGI_FORMAT_R16G16B16A16_FLOAT;
                srcLoc.PlacedFootprint.Footprint.Width = width;
                srcLoc.PlacedFootprint.Footprint.Height = height;
                srcLoc.PlacedFootprint.Footprint.Depth = 1;
                srcLoc.PlacedFootprint.Footprint.RowPitch = targets.inUploadPitch;
                cmdList->CopyTextureRegion(&dstLoc, 0, 0, 0, &srcLoc, nullptr);

                D3D12_RESOURCE_BARRIER bDlssIn2[3] = {
                    makeTransition(rt.pingTex.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
                    makeTransition(rt.ndcDepthTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE),
                    makeTransition(rt.motionVecTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE)
                };
                cmdList->ResourceBarrier(3, bDlssIn2);

                bool dlssOk = evaluateSr(rt.pingTex.Get(), 0.f, 0.f);

                if (dlssOk) {
                    auto bOutCopy = makeTransition(targets.outTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE);
                    cmdList->ResourceBarrier(1, &bOutCopy);
                    copyTexToRb(targets.outTex.Get(), targets.outReadback.Get(), DXGI_FORMAT_R16G16B16A16_FLOAT, displayWidth, displayHeight, targets.outRowPitch);
                }

                std::vector<D3D12_RESOURCE_BARRIER> bRes2;
                bRes2.push_back(makeTransition(rt.pingTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                bRes2.push_back(makeTransition(rt.ndcDepthTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                bRes2.push_back(makeTransition(rt.motionVecTex.Get(), D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                if (dlssOk) {
                    bRes2.push_back(makeTransition(targets.outTex.Get(), D3D12_RESOURCE_STATE_COPY_SOURCE, D3D12_RESOURCE_STATE_UNORDERED_ACCESS));
                }
                cmdList->ResourceBarrier(static_cast<UINT>(bRes2.size()), bRes2.data());

                cmdList->Close();
                ID3D12CommandList* lists2[] = { cmdList.Get() };
                queue->ExecuteCommandLists(1, lists2);
                waitGpu();

                if (dlssOk && unpackReadback(targets.outReadback.Get(), displayHeight, targets.outRowPitch, static_cast<size_t>(displayWidth) * 8u, hostDisplayColorRgba16f.data())) {
                    if (selectedProvider != 0 || !dlss.upscalesAlpha) {
                        patchDisplayAlpha();
                    }
                    dlssOutputReady = true;
                }
            }
        }

        // 6. Optional NVIDIA DLSS Frame Generation / Multi Frame Generation (playback-only)
        if (wantDlssFg) {
            ID3D12Resource* fgColorSrc = dlssOutputReady ? dlss.outTex.Get() : finalColorTex;
            const uint32_t fgSrcW = dlssOutputReady ? displayWidth : width;
            const uint32_t fgSrcH = dlssOutputReady ? displayHeight : height;
            const bool fgReset = params.dlssFgReset || !hasPrevFrame;
            if (zeroCopyDispatched && wantZeroCopyFg) {
                waitFgCmdDone();
                ID3D12Resource* genPtrs[kRtxFgMaxGenFrames] = {};
                for (uint32_t gi = 0u; gi < zcFgSlotCount; ++gi) {
                    genPtrs[gi] = interopFgGenOut[gi].tex.Get();
                }
                const uint64_t dxDone = interopFenceVal.fetch_add(1, std::memory_order_acq_rel) + 1;
                uint32_t zcGenCount = 0u;
                bool zcOk = dlssFg.evaluateMultiFrameZeroCopy(
                    device.Get(), fgCmdAlloc.Get(), fgCmdList.Get(), queue.Get(),
                    glToDxFence.Get(), 0ull, interopFence.Get(), dxDone,
                    fgColorSrc, D3D12_RESOURCE_STATE_UNORDERED_ACCESS, fgSrcW, fgSrcH,
                    rt.compDepthTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS,
                    rt.ndcDepthTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS,
                    rt.motionVecTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS,
                    genPtrs, zcFgSlotCount,
                    width, height,
                    displayWidth, displayHeight,
                    params,
                    -jitterX, -jitterY,
                    params.dlssFgMultiplier,
                    fgReset,
                    false,
                    zcGenCount
                );
                if (!zcOk) {
                    // Always signal dxDone so GL waitSemaphoreEXT never stalls even if FG failed!
                    queue->Signal(interopFence.Get(), dxDone);
                    zcGenCount = 0u;
                }
                const uint64_t fv = ++fenceVal;
                queue->Signal(fence.Get(), fv);
                fgInFlightFenceVal = fv;
                dx12InFlight = true;
                outInterop->dx12DoneFenceVal = dxDone;
                outInterop->fgGenCount = zcGenCount;
                for (uint32_t gi = 0u; gi < zcGenCount; ++gi) {
                    outInterop->fgGen[gi] = interopFgGenOut[gi].toExport();
                }
            } else if (dlssFg.ensureFeature(
                    device.Get(), hD3d12, cmdAlloc.Get(), cmdList.Get(), queue.Get(),
                    [&]() { waitGpu(); },
                    width, height, displayWidth, displayHeight)) {
                dlssFg.evaluateMultiFrame(
                    device.Get(), cmdAlloc.Get(), cmdList.Get(), queue.Get(),
                    [&]() { waitGpu(); },
                    fgColorSrc, fgSrcW, fgSrcH,
                    rt.compDepthTex.Get(),
                    rt.ndcDepthTex.Get(),
                    rt.motionVecTex.Get(),
                    width, height,
                    displayWidth, displayHeight,
                    params,
                    -jitterX, -jitterY,
                    params.dlssFgMultiplier,
                    fgReset
                );
            }
        }

        std::memcpy(prevFrameViewProj, params.viewProj, sizeof(prevFrameViewProj));
        hasPrevFrame = true;
        prevUsedOidn = useOidn;
        prevUsedRr = useDlssRr;
        prevTemporalRr = temporalRr;
        dlssResetPending = false;
        ++dlssFrameIndex;
        dynLayoutRendered = true;
        ovLayoutRendered = true;
        instLayoutRendered = true;
        lastRenderedInstWorlds = curInstWorlds;
        lastRenderedInstFirstTris = curInstFirstTris;
        lastRtxMvecValid = (cb.useDlss != 0u);
        if (lastRtxMvecValid) {
            std::memcpy(lastRtxMvecVp, params.viewProj, sizeof(lastRtxMvecVp));
        }

        sampleIdx = newSampleCount;
        if (zeroCopyDispatched) {
            outRgba16f = nullptr;
            outColorW = dlssOutputReady ? displayWidth : width;
            outColorH = dlssOutputReady ? displayHeight : height;
            outDepth32f = nullptr;
            outDepthW = width;
            outDepthH = height;
            if (volActive) {
                if (outVolFogRgba16f) *outVolFogRgba16f = nullptr;
                if (outVolW) *outVolW = width;
                if (outVolH) *outVolH = height;
            }
            return true;
        }
        if (dlssOutputReady) {
            outRgba16f = directColorPtr ? directColorPtr : hostDisplayColorRgba16f.data();
            outColorW = displayWidth;
            outColorH = displayHeight;
        } else {
            outRgba16f = directColorPtr ? directColorPtr : hostColorRgba16f.data();
            outColorW = width;
            outColorH = height;
        }
        outDepth32f = directDepthPtr ? directDepthPtr : hostDepth32f.data();
        outDepthW = width;
        outDepthH = height;
        if (volActive) {
            if (outVolFogRgba16f) *outVolFogRgba16f = directVolPtr ? directVolPtr : hostVolFogRgba16f.data();
            if (outVolW) *outVolW = width;
            if (outVolH) *outVolH = height;
        }
        return true;
    }
};

RtxEngine::RtxEngine() : m_impl(new Impl()) {}
RtxEngine::~RtxEngine() {
    if (isProcessShuttingDown()) {
        m_impl = nullptr;
        return;
    }
    shutdown();
    delete m_impl;
    m_impl = nullptr;
}

bool RtxEngine::initialize(const std::string& shaderDir) { return m_impl->init(shaderDir); }
void RtxEngine::shutdown() { if (m_impl) m_impl->shutdown(); }
bool RtxEngine::isAvailable() const { return m_impl && m_impl->available; }
const std::string& RtxEngine::lastError() const { return m_impl->err; }
RtxCompileProgress RtxEngine::shaderCompileProgress() const { return m_impl ? m_impl->getCompileProgress() : RtxCompileProgress{}; }

RtxGpuInfo RtxEngine::classifyNvidiaGpu(const std::string& name, uint32_t vendorId, uint32_t deviceId) {
    RtxGpuInfo info;
    info.name = name;
    info.vendorId = vendorId;
    info.deviceId = deviceId;
    info.rtxSeries = 0;
    info.dlssFgHwMaxMult = 1;

    std::string up;
    up.reserve(name.size());
    for (unsigned char ch : name) {
        up.push_back(static_cast<char>(std::toupper(ch)));
    }

    const bool isNvidia = (vendorId == 0x10DEu) ||
                          (vendorId == 0u && (up.find("NVIDIA") != std::string::npos ||
                                              up.find("GEFORCE") != std::string::npos ||
                                              up.find("RTX") != std::string::npos));
    if (!isNvidia) {
        return info;
    }

    // 1. Check Ada Lovelace workstation cards BEFORE generic 5000/6000 digits (e.g. "RTX 5000 Ada Generation")
    if (up.find("ADA") != std::string::npos ||
        up.find(" L40") != std::string::npos ||
        up.find(" L4") != std::string::npos) {
        info.rtxSeries = 40;
        info.dlssFgHwMaxMult = 2;
        return info;
    }
    // 2. Blackwell / RTX 50 Series / RTX PRO Blackwell (DLSS 4 & 4.5 Multi Frame Generation up to 6x)
    if (up.find("BLACKWELL") != std::string::npos ||
        up.find("RTX 50") != std::string::npos ||
        up.find("RTX PRO ") != std::string::npos) {
        info.rtxSeries = 50;
        info.dlssFgHwMaxMult = 6;
        return info;
    }
    // 3. Ada Lovelace / RTX 40 Series (DLSS 3 Frame Generation 2x)
    if (up.find("RTX 40") != std::string::npos) {
        info.rtxSeries = 40;
        info.dlssFgHwMaxMult = 2;
        return info;
    }
    // 4. Ampere / RTX 30 Series & RTX Axxxx workstation (no HW Optical Flow FG)
    if (up.find("RTX A") != std::string::npos ||
        up.find("RTX 30") != std::string::npos ||
        up.find("A100") != std::string::npos ||
        up.find("A40") != std::string::npos) {
        info.rtxSeries = 30;
        info.dlssFgHwMaxMult = 1;
        return info;
    }
    // 5. Turing / RTX 20 Series / Quadro RTX / Titan RTX
    if (up.find("RTX 20") != std::string::npos ||
        up.find("QUADRO RTX") != std::string::npos ||
        up.find("TITAN RTX") != std::string::npos) {
        info.rtxSeries = 20;
        info.dlssFgHwMaxMult = 1;
        return info;
    }
    // 6. Future RTX 60xx+ naming ("RTX NNNN")
    size_t rtxPos = up.find("RTX ");
    if (rtxPos != std::string::npos) {
        size_t i = rtxPos + 4;
        while (i < up.size() && up[i] == ' ') ++i;
        int modelNum = 0;
        int digits = 0;
        while (i < up.size() && std::isdigit(static_cast<unsigned char>(up[i])) && digits < 5) {
            modelNum = modelNum * 10 + (up[i] - '0');
            ++i;
            ++digits;
        }
        if (digits == 4) {
            int series = (modelNum / 1000) * 10;
            if (series >= 50) {
                info.rtxSeries = series;
                info.dlssFgHwMaxMult = 6;
                return info;
            } else if (series == 40) {
                info.rtxSeries = 40;
                info.dlssFgHwMaxMult = 2;
                return info;
            } else if (series == 30 || series == 20) {
                info.rtxSeries = series;
                info.dlssFgHwMaxMult = 1;
                return info;
            }
        }
    }
    // 7. PCI Device ID fallback for NVIDIA adapters with custom OEM names
    if (vendorId == 0x10DEu && deviceId != 0u) {
        if (deviceId >= 0x2B00u && deviceId <= 0x2F9Fu) {
            info.rtxSeries = 50;
            info.dlssFgHwMaxMult = 6;
        } else if (deviceId >= 0x2680u && deviceId <= 0x28FFu) {
            info.rtxSeries = 40;
            info.dlssFgHwMaxMult = 2;
        } else if (deviceId >= 0x2200u && deviceId <= 0x25FFu) {
            info.rtxSeries = 30;
            info.dlssFgHwMaxMult = 1;
        } else if (deviceId >= 0x1E00u && deviceId <= 0x21FFu) {
            info.rtxSeries = 20;
            info.dlssFgHwMaxMult = 1;
        }
    }
    return info;
}

RtxGpuInfo RtxEngine::probeGpuInfo() {
    static bool sProbed = false;
    static RtxGpuInfo sCached;
    if (sProbed) return sCached;
    sProbed = true;

    HMODULE hDxgi = LoadLibraryA("dxgi.dll");
    if (!hDxgi) return sCached;
    auto fnCreateFactory1 = reinterpret_cast<HRESULT(WINAPI*)(REFIID, void**)>(
        GetProcAddress(hDxgi, "CreateDXGIFactory1"));
    if (fnCreateFactory1) {
        ComPtr<IDXGIFactory1> fac;
        if (SUCCEEDED(fnCreateFactory1(IID_PPV_ARGS(&fac))) && fac) {
            RtxGpuInfo fallback;
            bool hasFallback = false;
            for (UINT idx = 0; ; ++idx) {
                ComPtr<IDXGIAdapter1> adp;
                if (FAILED(fac->EnumAdapters1(idx, &adp)) || !adp) break;
                DXGI_ADAPTER_DESC1 ad = {};
                if (FAILED(adp->GetDesc1(&ad))) continue;
                if (ad.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) continue;
                RtxGpuInfo cand = classifyNvidiaGpu(wideToUtf8(ad.Description), ad.VendorId, ad.DeviceId);
                if (ad.VendorId == 0x10DEu) {
                    sCached = cand;
                    break;
                }
                if (!hasFallback) {
                    fallback = cand;
                    hasFallback = true;
                }
            }
            if (sCached.name.empty() && hasFallback) {
                sCached = fallback;
            }
        }
    }
    FreeLibrary(hDxgi);
    return sCached;
}

const RtxGpuInfo& RtxEngine::gpuInfo() const {
    static RtxGpuInfo sEmpty;
    if (m_impl && !m_impl->gpuInfo.name.empty()) return m_impl->gpuInfo;
    return sEmpty;
}

int RtxEngine::oidnDeviceType() const { return (m_impl && m_impl->oidn.available) ? m_impl->oidn.deviceType : 0; }
const std::string& RtxEngine::oidnStatusString() const { return m_impl->oidn.status; }
bool RtxEngine::probeOidnInstalled(const std::string& hintDir) { return !findOidnDllPath(hintDir).empty(); }
int RtxEngine::upscalerStatus(uint32_t provider) const {
    return m_impl && provider == m_impl->selectedProvider ? m_impl->temporalStatus.load() : 0;
}

const std::string& RtxEngine::altUpscalerInfo() const {
    thread_local std::string snapshot;
    std::lock_guard<std::mutex> lock(m_impl->temporalInfoMutex);
    snapshot = m_impl->temporalInfo;
    return snapshot;
}

bool RtxEngine::isDlssAvailable() const { return m_impl && m_impl->dlss.available; }
bool RtxEngine::isDlssRrAvailable() const { return m_impl && m_impl->dlss.rrAvailable; }
const std::string& RtxEngine::dlssStatusString() const { return m_impl->dlss.status; }
bool RtxEngine::probeDlssInstalled(const std::string& hintDir) { return !findDlssDllDir(hintDir).empty(); }
bool RtxEngine::probeDlssRrInstalled(const std::string& hintDir) { return !findDlssRrDllDir(hintDir).empty(); }
bool RtxEngine::isDlssFgAvailable() const { return m_impl && m_impl->dlssFg.available; }
bool RtxEngine::isFsrFgAvailable() const {
    return m_impl && m_impl->available && m_impl->device &&
           m_impl->fsr.initialize(m_impl->device.Get(), m_impl->pluginDirectory) &&
           m_impl->fsr.frameGenerationAvailable();
}
int RtxEngine::dlssFgMaxMultiplier() const {
    if (!m_impl) return 1;
    if (m_impl->dlssFg.available) return m_impl->dlssFg.maxMultiplier;
    return 1;
}
const std::string& RtxEngine::dlssFgStatusString() const { return m_impl->dlssFg.status; }
const std::string& RtxEngine::dlssFgLastDiag() const {
    static const std::string kNoImpl = "no_impl";
    return m_impl ? m_impl->dlssFg.lastDiag : kNoImpl;
}
bool RtxEngine::probeDlssFgInstalled(const std::string& hintDir) { return !findDlssFgDllDir(hintDir).empty(); }
uint32_t RtxEngine::generatedFrameCount() const { return m_impl ? m_impl->dlssFg.lastGeneratedCount : 0u; }
const uint16_t* RtxEngine::getGeneratedFrame(uint32_t idx, uint32_t& outW, uint32_t& outH) const {
    outW = 0u;
    outH = 0u;
    if (!m_impl || idx >= m_impl->dlssFg.lastGeneratedCount || idx >= DlssFgBackend::kMaxGeneratedFrames) {
        return nullptr;
    }
    const auto& buf = m_impl->dlssFg.hostGenFrames[idx];
    if (buf.empty()) return nullptr;
    outW = m_impl->dlssFg.lastGeneratedW;
    outH = m_impl->dlssFg.lastGeneratedH;
    return buf.data();
}
bool RtxEngine::uploadScene(const RtxSceneUpload& scene) {
    if (m_impl && m_impl->dx12InFlight) m_impl->waitGpu();
    return m_impl->uploadScene(scene);
}
bool RtxEngine::updateMaterials(const std::vector<RtxMaterial>& materials, const std::vector<RtxTextureUpload>& textures) {
    if (m_impl && m_impl->dx12InFlight) m_impl->waitGpu();
    return m_impl->updateMaterials(materials, textures);
}
bool RtxEngine::updateOverlay(
    const RtxGeometryGroup& ovBoth,
    const RtxGeometryGroup& ovShadowOnly,
    const RtxGeometryGroup& ovPrimaryOnly,
    const std::vector<RtxMaterial>& materials,
    const std::vector<RtxTextureUpload>& textures,
    const std::vector<RtxTriMatPatch>& triMatPatches,
    const std::vector<RtxInstanceDesc>& liveInstances,
    bool isolatedOnly
) {
    if (m_impl && m_impl->dx12InFlight) m_impl->waitGpu();
    return m_impl->updateOverlay(ovBoth, ovShadowOnly, ovPrimaryOnly, materials, textures, triMatPatches, liveInstances, isolatedOnly);
}
bool RtxEngine::updateDynamicAndOverlay(
    const RtxGeometryGroup& dynBoth,
    const RtxGeometryGroup& dynShadowOnly,
    const RtxGeometryGroup& dynPrimaryOnly,
    const RtxGeometryGroup& ovBoth,
    const RtxGeometryGroup& ovShadowOnly,
    const RtxGeometryGroup& ovPrimaryOnly,
    const std::vector<RtxVertRange>& retiredStaticVertRanges,
    const std::vector<RtxMaterial>& materials,
    const std::vector<RtxTextureUpload>& textures,
    const std::vector<RtxTriMatPatch>& triMatPatches,
    const std::vector<RtxInstanceDesc>& liveInstances,
    bool reuseExistingDyn
) {
    if (m_impl && m_impl->dx12InFlight) m_impl->waitGpu();
    return m_impl->updateDynamicAndOverlay(
        dynBoth, dynShadowOnly, dynPrimaryOnly,
        ovBoth, ovShadowOnly, ovPrimaryOnly,
        retiredStaticVertRanges, materials, textures, triMatPatches, liveInstances,
        reuseExistingDyn
    );
}
bool RtxEngine::updateDynamicVertices(const RtxVertex* dynVerts, uint32_t dynVertCount, uint32_t dirtyStart, uint32_t dirtyCount, bool uvOnly) {
    if (m_impl && m_impl->dx12InFlight) m_impl->waitGpu();
    return m_impl->updateDynamicVertices(dynVerts, dynVertCount, dirtyStart, dirtyCount, uvOnly);
}
bool RtxEngine::preparePlaybackCache(uint32_t count) {
    return m_impl && m_impl->preparePlaybackCache(count);
}
bool RtxEngine::updatePlaybackVertices(const RtxVertex* v,uint32_t n,uint64_t key,uint32_t start,uint32_t length) {
    return m_impl && m_impl->updatePlaybackVertices(v,n,key,start,length);
}
void RtxEngine::releasePlaybackCache() {
    if (m_impl) m_impl->releasePlaybackCache();
}
std::string RtxEngine::playbackCacheStats() const {
    if (!m_impl) return "cache=off";
    const auto& m = *m_impl;
    std::ostringstream out;
    out << "cache=" << (m.playbackLimit ? "on" : "off") << " frames=" << m.playbackSlots.size()
        << "/" << m.playbackLimit << " surplusMiB=" << (m.playbackHeadroom >> 20)
        << " usedMiB=" << ((m.playbackFrameBytes*m.playbackSlots.size()+m.playbackImageBytes) >> 20)
        << " images=" << m.playbackImages.size() << " replay=" << m.playbackReplays
        << " hits=" << m.playbackHits << " misses=" << m.playbackMisses;
    return out.str();
}
RtxVertex* RtxEngine::beginDynamicStaging(const RtxVertex* seedVerts, uint32_t expectedCount) {
    if (m_impl) m_impl->waitPlaybackUpload();
    return m_impl->beginDynamicStaging(seedVerts, expectedCount);
}
bool RtxEngine::commitDynamicStaging(uint32_t expectedCount, uint32_t dirtyStart, uint32_t dirtyCount, bool uvOnly) {
    if (m_impl && m_impl->dx12InFlight) m_impl->waitGpu();
    return m_impl->commitDynamicStaging(expectedCount, dirtyStart, dirtyCount, uvOnly);
}
RtxVertex* RtxEngine::beginOverlayStaging(const RtxVertex* seedVerts, uint32_t expectedCount) {
    if (m_impl && m_impl->dx12InFlight) m_impl->waitGpu();
    return m_impl->beginOverlayStaging(seedVerts, expectedCount);
}
bool RtxEngine::commitOverlayStaging(uint32_t expectedCount, uint32_t dirtyStart, uint32_t dirtyCount, bool uvOnly) {
    if (m_impl && m_impl->dx12InFlight) m_impl->waitGpu();
    return m_impl->commitOverlayStaging(expectedCount, dirtyStart, dirtyCount, uvOnly);
}
bool RtxEngine::updateOverlayVertices(const RtxVertex* ovVerts, uint32_t ovVertCount, uint32_t dirtyStart, uint32_t dirtyCount, bool uvOnly) {
    if (m_impl && m_impl->dx12InFlight) m_impl->waitGpu();
    return m_impl->updateOverlayVertices(ovVerts, ovVertCount, dirtyStart, dirtyCount, uvOnly);
}
bool RtxEngine::updateStaticVerticesRange(uint32_t firstVert, const RtxVertex* verts, uint32_t vertCount) {
    if (m_impl && m_impl->dx12InFlight) m_impl->waitGpu();
    return m_impl->updateStaticVerticesRange(firstVert, verts, vertCount);
}
uint32_t RtxEngine::dynamicVertexCount() const { return m_impl ? m_impl->dynVertCount : 0u; }
uint32_t RtxEngine::overlayVertexCount() const { return m_impl ? m_impl->overlayVertCount : 0u; }
bool RtxEngine::hasVolumeMesh() const { return m_impl ? m_impl->hasAnyVolumeMesh : false; }
bool RtxEngine::pickSurface(const float ray[24], uint32_t& packedMaterial, int& instance) {
    return m_impl && m_impl->pickSurface(ray, packedMaterial, instance);
}

void RtxEngine::setAbsentStaticObjects(const std::vector<uint32_t>& ids) {
    if (!m_impl) return;
    auto& flags = m_impl->absentStaticObjects;
    flags.clear();
    for (auto id : ids) {
        if (!id || id > 0xffffu) continue;
        if (flags.size() <= id) flags.resize(id + 1u, 0);
        flags[id] = 1;
    }
}

bool RtxEngine::updateInstances(const std::vector<RtxInstanceDesc>& newInstances) {
    if (m_impl && m_impl->dx12InFlight) m_impl->waitGpu();
    return m_impl->updateInstances(newInstances);
}
bool RtxEngine::uploadSkyEnv(int width, int height, const float* rgba32f) {
    if (m_impl && m_impl->dx12InFlight) m_impl->waitGpu();
    return m_impl->uploadSkyEnv(width, height, rgba32f);
}
void RtxEngine::uploadLightLinkMasks(const uint32_t* masks, uint32_t objCount) {
    if (!m_impl || !m_impl->available || !m_impl->lightLinkBufPtr || !masks || objCount == 0u) return;
    if (m_impl->dx12InFlight) m_impl->waitGpu();
    uint32_t clamped = std::min(objCount, kMaxLightLinkObjs);
    std::memcpy(m_impl->lightLinkBufPtr, masks, static_cast<size_t>(clamped) * kLightLinkWordsPerObj * sizeof(uint32_t));
}

void RtxEngine::uploadLightBlockers(const RtxLightBlocker* blockers, uint32_t count) {
    if (!m_impl || !m_impl->available || !m_impl->lightBlockerBufPtr || !blockers || count == 0u) return;
    if (m_impl->dx12InFlight) m_impl->waitGpu();
    uint32_t clamped = std::min(count, kMaxLightBlockers);
    std::memcpy(m_impl->lightBlockerBufPtr, blockers, static_cast<size_t>(clamped) * sizeof(RtxLightBlocker));
}

void RtxEngine::uploadProjLayers(const RtxWorldProjLayer* layers, uint32_t count) {
    if (!m_impl || !m_impl->available || !m_impl->projLayerBufPtr || !layers || count == 0u) return;
    if (m_impl->dx12InFlight) m_impl->waitGpu();
    uint32_t clamped = std::min(count, kMaxProjLayers);
    std::memcpy(m_impl->projLayerBufPtr, layers, static_cast<size_t>(clamped) * sizeof(RtxWorldProjLayer));
}

void RtxEngine::uploadToonData(const RtxToonData* data, uint32_t count) {
    if (!m_impl || !m_impl->available || !m_impl->toonDataBufPtr || !data || count == 0u) return;
    if (m_impl->dx12InFlight) m_impl->waitGpu();
    uint32_t clamped = std::min(count, kMaxToonData);
    std::memcpy(m_impl->toonDataBufPtr, data, static_cast<size_t>(clamped) * sizeof(RtxToonData));
}

void RtxEngine::uploadMeshLightTris(const RtxMeshLightTri* tris, uint32_t count) {
    if (!m_impl || !m_impl->available) return;
    constexpr uint32_t kMaxMeshLightTris = 262144u;
    uint32_t clamped = (tris && count > 0u) ? std::min(count, kMaxMeshLightTris) : 0u;
    // Fast FNV-1a hash to skip redundant uploads & accumulation resets when mesh light geometry is unchanged
    uint64_t h = 14695981039346656037ULL ^ static_cast<uint64_t>(clamped);
    if (clamped > 0u) {
        const uint64_t* q = reinterpret_cast<const uint64_t*>(tris);
        const size_t nWords = (static_cast<size_t>(clamped) * sizeof(RtxMeshLightTri)) / sizeof(uint64_t);
        for (size_t i = 0; i < nWords; ++i) {
            h ^= q[i];
            h *= 1099511628211ULL;
        }
    }
    if (h == m_impl->lastMeshLightTriHash) return;
    if (m_impl->dx12InFlight) m_impl->waitGpu();
    if (clamped > m_impl->meshLightTriCap) {
        uint32_t newCap = std::max(clamped, m_impl->meshLightTriCap * 2u);
        newCap = std::min(newCap, kMaxMeshLightTris);
        if (m_impl->meshLightTriBuf && m_impl->meshLightTriBufPtr) {
            D3D12_RANGE zMl = { 0, 0 };
            m_impl->meshLightTriBuf->Unmap(0, &zMl);
            m_impl->meshLightTriBufPtr = nullptr;
        }
        m_impl->meshLightTriBuf.Reset();
        if (!m_impl->createUploadBuffer(nullptr, static_cast<size_t>(newCap) * sizeof(RtxMeshLightTri), m_impl->meshLightTriBuf)) {
            m_impl->meshLightTriCap = 0;
            return;
        }
        D3D12_RANGE zMl = { 0, 0 };
        if (FAILED(m_impl->meshLightTriBuf->Map(0, &zMl, reinterpret_cast<void**>(&m_impl->meshLightTriBufPtr)))) {
            m_impl->meshLightTriBufPtr = nullptr;
            m_impl->meshLightTriCap = 0;
            return;
        }
        m_impl->meshLightTriCap = newCap;
        m_impl->writeBufferSrv(kDescMeshLightTris, m_impl->meshLightTriBuf.Get(), newCap, sizeof(RtxMeshLightTri));
    }
    if (clamped > 0u && m_impl->meshLightTriBufPtr) {
        std::memcpy(m_impl->meshLightTriBufPtr, tris, static_cast<size_t>(clamped) * sizeof(RtxMeshLightTri));
    }
    m_impl->lastMeshLightTriHash = h;
    m_impl->sampleIdx = 0;
    m_impl->oidnAuxDirty = true;
}

void RtxEngine::uploadUdimTables(const RtxUdimSet* sets, uint32_t setCount, const int32_t* tileMap, uint32_t tileMapCount) {
    if (!m_impl || !m_impl->available || !m_impl->udimSetBufPtr || !m_impl->udimTileMapBufPtr) return;
    uint32_t clampedSets = (sets && setCount > 0u) ? std::min(setCount, kMaxUdimSets) : 0u;
    uint32_t clampedMap = (tileMap && tileMapCount > 0u) ? std::min(tileMapCount, kMaxUdimTileEntries) : 0u;
    uint64_t h = 14695981039346656037ULL ^ (static_cast<uint64_t>(clampedSets) << 32u) ^ static_cast<uint64_t>(clampedMap);
    if (clampedSets > 0u) {
        const uint32_t* p = reinterpret_cast<const uint32_t*>(sets);
        const size_t nWords = (static_cast<size_t>(clampedSets) * sizeof(RtxUdimSet)) / sizeof(uint32_t);
        for (size_t i = 0; i < nWords; ++i) {
            h ^= static_cast<uint64_t>(p[i]);
            h *= 1099511628211ULL;
        }
    }
    if (clampedMap > 0u) {
        for (uint32_t i = 0; i < clampedMap; ++i) {
            h ^= static_cast<uint64_t>(static_cast<uint32_t>(tileMap[i]));
            h *= 1099511628211ULL;
        }
    }
    if (h == m_impl->lastUdimTableHash) return;
    if (m_impl->dx12InFlight) m_impl->waitGpu();
    RtxUdimSet* dstSets = reinterpret_cast<RtxUdimSet*>(m_impl->udimSetBufPtr);
    if (clampedSets > 0u) {
        std::memcpy(dstSets, sets, static_cast<size_t>(clampedSets) * sizeof(RtxUdimSet));
    }
    for (uint32_t i = clampedSets; i < kMaxUdimSets; ++i) {
        dstSets[i] = { 0, 0, 0, 0, 0u, -1, 0u, 0u };
    }
    int32_t* dstMap = reinterpret_cast<int32_t*>(m_impl->udimTileMapBufPtr);
    if (clampedMap > 0u) {
        std::memcpy(dstMap, tileMap, static_cast<size_t>(clampedMap) * sizeof(int32_t));
    }
    if (clampedMap < kMaxUdimTileEntries) {
        std::memset(dstMap + clampedMap, 0xFF, static_cast<size_t>(kMaxUdimTileEntries - clampedMap) * sizeof(int32_t));
    }
    m_impl->lastUdimTableHash = h;
    m_impl->sampleIdx = 0;
    m_impl->oidnAuxDirty = true;
}

void RtxEngine::uploadOslData(
    const RtxOslInstr* instrs, uint32_t instrCount,
    const float* consts4, uint32_t constCount,
    const float* params4, uint32_t paramCount,
    const RtxOslProbe* probes, uint32_t probeCount,
    const RtxOslStage* stages, uint32_t stageCount,
    const RtxOslBinding* bindings, uint32_t bindingCount
) {
    if (!m_impl || !m_impl->available) return;
    if (!bindings || bindingCount == 0u || !stages || stageCount == 0u) {
        if (m_impl->oslBindingCount != 0u) {
            if (m_impl->dx12InFlight) m_impl->waitGpu();
            m_impl->oslBindingCount = 0u;
            m_impl->lastOslDataHash = 0ull;
            m_impl->sampleIdx = 0u;
            m_impl->oidnAuxDirty = true;
            m_impl->rtSlots[0].oslValid = false;
            m_impl->rtSlots[1].oslValid = false;
        }
        return;
    }

    auto hashBytes = [](uint64_t h, const void* data, size_t nBytes) -> uint64_t {
        if (!data || nBytes == 0) return h;
        const uint8_t* p = reinterpret_cast<const uint8_t*>(data);
        size_t i = 0;
        for (; i + 8 <= nBytes; i += 8) {
            uint64_t v = 0;
            std::memcpy(&v, p + i, 8);
            h ^= v;
            h *= 1099511628211ULL;
        }
        for (; i < nBytes; ++i) {
            h ^= static_cast<uint64_t>(p[i]);
            h *= 1099511628211ULL;
        }
        return h;
    };
    uint64_t h = 14695981039346656037ULL;
    const uint32_t counts[6] = { instrCount, constCount, paramCount, probeCount, stageCount, bindingCount };
    h = hashBytes(h, counts, sizeof(counts));
    h = hashBytes(h, instrs, static_cast<size_t>(instrCount) * sizeof(RtxOslInstr));
    h = hashBytes(h, consts4, static_cast<size_t>(constCount) * sizeof(float) * 4u);
    h = hashBytes(h, params4, static_cast<size_t>(paramCount) * sizeof(float) * 4u);
    h = hashBytes(h, probes, static_cast<size_t>(probeCount) * sizeof(RtxOslProbe));
    h = hashBytes(h, stages, static_cast<size_t>(stageCount) * sizeof(RtxOslStage));
    h = hashBytes(h, bindings, static_cast<size_t>(bindingCount) * sizeof(RtxOslBinding));
    if (h == m_impl->lastOslDataHash && m_impl->oslBindingCount == bindingCount) return;

    if (m_impl->dx12InFlight) m_impl->waitGpu();

    auto ensureAndCopy = [&](ComPtr<ID3D12Resource>& buf, uint8_t*& ptr, uint32_t& cap,
                             const void* src, uint32_t count, uint32_t padExtra, uint32_t elemSize, uint32_t descSlot) -> bool {
        uint32_t need = std::max(count + padExtra, 1u);
        if (need > cap || !buf || !ptr) {
            uint32_t newCap = std::max(need, cap * 2u);
            if (buf && ptr) {
                D3D12_RANGE z = { 0, 0 };
                buf->Unmap(0, &z);
                ptr = nullptr;
            }
            buf.Reset();
            if (!m_impl->createUploadBuffer(nullptr, static_cast<size_t>(newCap) * elemSize, buf)) {
                cap = 0;
                return false;
            }
            D3D12_RANGE z = { 0, 0 };
            if (FAILED(buf->Map(0, &z, reinterpret_cast<void**>(&ptr))) || !ptr) {
                ptr = nullptr;
                cap = 0;
                return false;
            }
            cap = newCap;
            m_impl->writeBufferSrv(descSlot, buf.Get(), cap, elemSize);
        }
        if (src && count > 0u) {
            std::memcpy(ptr, src, static_cast<size_t>(count) * elemSize);
        }
        if (padExtra > 0u) {
            std::memset(ptr + static_cast<size_t>(count) * elemSize, 0, static_cast<size_t>(padExtra) * elemSize);
        }
        return true;
    };

    bool ok = true;
    ok &= ensureAndCopy(m_impl->oslInstrBuf, m_impl->oslInstrPtr, m_impl->oslInstrCap, instrs, instrCount, 1u, sizeof(RtxOslInstr), kDescOslInstrs);
    ok &= ensureAndCopy(m_impl->oslConstBuf, m_impl->oslConstPtr, m_impl->oslConstCap, consts4, constCount, 1u, sizeof(float) * 4u, kDescOslConsts);
    ok &= ensureAndCopy(m_impl->oslParamBuf, m_impl->oslParamPtr, m_impl->oslParamCap, params4, paramCount, 64u, sizeof(float) * 4u, kDescOslParams);
    ok &= ensureAndCopy(m_impl->oslProbeBuf, m_impl->oslProbePtr, m_impl->oslProbeCap, probes, probeCount, 1u, sizeof(RtxOslProbe), kDescOslProbes);
    ok &= ensureAndCopy(m_impl->oslStageBuf, m_impl->oslStagePtr, m_impl->oslStageCap, stages, stageCount, 1u, sizeof(RtxOslStage), kDescOslStages);
    ok &= ensureAndCopy(m_impl->oslBindingBuf, m_impl->oslBindingPtr, m_impl->oslBindingCap, bindings, bindingCount, 1u, sizeof(RtxOslBinding), kDescOslBindings);
    if (!ok) {
        m_impl->oslBindingCount = 0u;
        return;
    }
    m_impl->oslBindingCount = bindingCount;
    m_impl->lastOslDataHash = h;
    m_impl->sampleIdx = 0u;
    m_impl->oidnAuxDirty = true;
    m_impl->rtSlots[0].oslValid = false;
    m_impl->rtSlots[1].oslValid = false;
}

void RtxEngine::uploadObjectTransforms(const float* invWorld3x4, const float* toWorld3x4, uint32_t objCount) {
    if (!m_impl || !m_impl->available || !invWorld3x4 || !toWorld3x4 || objCount == 0u) return;
    const uint32_t clamped = std::min(objCount, kMaxLightLinkObjs);
    const size_t nFloats = static_cast<size_t>(clamped) * 12u;
    const size_t nBytes = nFloats * sizeof(float);
    uint64_t h = 14695981039346656037ULL ^ static_cast<uint64_t>(clamped);
    const uint64_t* pA = reinterpret_cast<const uint64_t*>(invWorld3x4);
    const uint64_t* pB = reinterpret_cast<const uint64_t*>(toWorld3x4);
    const size_t nWords = nBytes / sizeof(uint64_t);
    for (size_t i = 0; i < nWords; ++i) {
        h ^= pA[i]; h *= 1099511628211ULL;
        h ^= pB[i]; h *= 1099511628211ULL;
    }
    if (h == m_impl->lastObjTransformHash) return;
    if (m_impl->dx12InFlight) m_impl->waitGpu();
    if (clamped > m_impl->objTransformCap || !m_impl->objInvWorldBuf || !m_impl->objToWorldBuf) {
        uint32_t newCap = std::min(std::max(clamped, m_impl->objTransformCap * 2u), kMaxLightLinkObjs);
        if (m_impl->objInvWorldBuf && m_impl->objInvWorldPtr) {
            D3D12_RANGE z = { 0, 0 }; m_impl->objInvWorldBuf->Unmap(0, &z); m_impl->objInvWorldPtr = nullptr;
        }
        if (m_impl->objToWorldBuf && m_impl->objToWorldPtr) {
            D3D12_RANGE z = { 0, 0 }; m_impl->objToWorldBuf->Unmap(0, &z); m_impl->objToWorldPtr = nullptr;
        }
        m_impl->objInvWorldBuf.Reset();
        m_impl->objToWorldBuf.Reset();
        if (!m_impl->createUploadBuffer(nullptr, static_cast<size_t>(newCap) * 12u * sizeof(float), m_impl->objInvWorldBuf) ||
            !m_impl->createUploadBuffer(nullptr, static_cast<size_t>(newCap) * 12u * sizeof(float), m_impl->objToWorldBuf)) {
            m_impl->objTransformCap = 0;
            return;
        }
        D3D12_RANGE z = { 0, 0 };
        if (FAILED(m_impl->objInvWorldBuf->Map(0, &z, reinterpret_cast<void**>(&m_impl->objInvWorldPtr))) ||
            FAILED(m_impl->objToWorldBuf->Map(0, &z, reinterpret_cast<void**>(&m_impl->objToWorldPtr)))) {
            m_impl->objInvWorldPtr = m_impl->objToWorldPtr = nullptr;
            m_impl->objTransformCap = 0;
            return;
        }
        m_impl->objTransformCap = newCap;
        m_impl->writeBufferSrv(kDescObjInvWorld, m_impl->objInvWorldBuf.Get(), newCap, sizeof(float) * 12u);
        m_impl->writeBufferSrv(kDescObjToWorld, m_impl->objToWorldBuf.Get(), newCap, sizeof(float) * 12u);
    }
    if (m_impl->objInvWorldPtr && m_impl->objToWorldPtr) {
        std::memcpy(m_impl->objInvWorldPtr, invWorld3x4, nBytes);
        std::memcpy(m_impl->objToWorldPtr, toWorld3x4, nBytes);
    }
    m_impl->lastObjTransformHash = h;
    if (m_impl->oslBindingCount > 0u) {
        m_impl->sampleIdx = 0u;
        m_impl->oidnAuxDirty = true;
        m_impl->rtSlots[0].oslValid = false;
        m_impl->rtSlots[1].oslValid = false;
    }
}

void RtxEngine::setOslJitDxil(const uint8_t* dxil, size_t dxilSize, uint64_t jitKey) {
    if (!m_impl || !m_impl->available || !m_impl->device || !m_impl->oslRootSig) return;
    if (!dxil || dxilSize < 64u) {
        if (m_impl->oslJitPso) {
            if (m_impl->dx12InFlight) m_impl->waitGpu();
            m_impl->oslJitPso.Reset();
            m_impl->oslJitKey = 0ull;
            m_impl->sampleIdx = 0u;
            m_impl->oidnAuxDirty = true;
            m_impl->rtSlots[0].oslValid = false;
            m_impl->rtSlots[1].oslValid = false;
        }
        return;
    }
    if (m_impl->oslJitPso && m_impl->oslJitKey == jitKey) return;
    D3D12_COMPUTE_PIPELINE_STATE_DESC psoDesc = {};
    psoDesc.pRootSignature = m_impl->oslRootSig.Get();
    psoDesc.CS = { dxil, dxilSize };
    ComPtr<ID3D12PipelineState> newPso;
    if (FAILED(m_impl->device->CreateComputePipelineState(&psoDesc, IID_PPV_ARGS(&newPso))) || !newPso) {
        return;
    }
    if (m_impl->dx12InFlight) m_impl->waitGpu();
    m_impl->oslJitPso = std::move(newPso);
    m_impl->oslJitKey = jitKey;
    m_impl->sampleIdx = 0u;
    m_impl->oidnAuxDirty = true;
    m_impl->rtSlots[0].oslValid = false;
    m_impl->rtSlots[1].oslValid = false;
}

void RtxEngine::resetAccumulation() {
    if (m_impl) {
        m_impl->sampleIdx = 0;
        m_impl->oidnAuxDirty = true;
        m_impl->nextCpuOidnTarget = 16u;
        m_impl->dlssResetPending = true;
        m_impl->hasPrevFrame = false;
        m_impl->lastFastOrbit = false;
        m_impl->lastInInteraction = false;
        m_impl->prevUsedOidn = false;
        m_impl->prevUsedRr = false;
        m_impl->prevTemporalRr = false;
        m_impl->lastRtxMvecValid = false;
        m_impl->rtSlots[0].hasVolHistory = false;
        m_impl->rtSlots[1].hasVolHistory = false;
        m_impl->rtSlots[0].oslValid = false;
        m_impl->rtSlots[1].oslValid = false;
        m_impl->dlssFg.resetHistory();
    }
}
void RtxEngine::resetSamplesOnly() {
    if (m_impl) {
        m_impl->sampleIdx = 0;
        m_impl->oidnAuxDirty = true;
        m_impl->nextCpuOidnTarget = 16u;
    }
}
void RtxEngine::resetFrameGen() {
    if (m_impl) {
        m_impl->dlssFg.resetHistory();
        // FSR external dispatch and readback always finish before returning to GL.
        m_impl->fsrFgTargets.releaseTargets();
    }
}
bool RtxEngine::evaluateExternalFrameGen(
    const uint16_t* rgba16f,
    const float* glDepth32f,
    uint32_t width,
    uint32_t height,
    const RtxFrameParams& params,
    bool forceReset
) {
    if (!m_impl || !m_impl->available) return false;
    if (params.upscaler == 1u) {
        auto& engine = *m_impl;
        auto& inputs = engine.dlssFg;
        inputs.lastGeneratedCount = 0;
        if (!isFsrFgAvailable() || !rgba16f || !glDepth32f || width < 64u || height < 64u) return false;
        engine.waitFgCmdDone();
        if (engine.dx12InFlight) engine.waitGpu();
        auto& targets = engine.fsrFgTargets;
        const bool resized = !targets.outTex || targets.outTex->GetDesc().Width != width ||
                             targets.outTex->GetDesc().Height != height;
        if (!engine.fsr.ensureFrameGeneration(width, height, width, height, DXGI_FORMAT_R16G16B16A16_FLOAT, false)) return false;
        if (resized && !targets.allocateTargets(engine.device.Get(), width, height, width, height, false)) return false;

        const bool reset = forceReset || resized || inputs.resetPending || !inputs.hasPrevExtVp;
        ID3D12Resource* sceneMotion = nullptr;
        ID3D12Resource* sceneDepth = nullptr;
        uint32_t motionW = 0, motionH = 0;
        if (params.fgUseSceneMotion && engine.lastRtxMvecValid && engine.activeRtSlot >= 0 &&
            std::equal(params.viewProj, params.viewProj + 16, engine.lastRtxMvecVp,
                       [](float a, float b) { return std::fabs(a - b) < 1e-4f; })) {
            const auto& rt = engine.rtSlots[engine.activeRtSlot];
            sceneMotion = rt.motionVecTex.Get(); sceneDepth = rt.compDepthTex.Get();
            motionW = rt.w; motionH = rt.h;
        }
        if (!inputs.prepareExternalFrame(engine.device.Get(), engine.hD3d12, engine.cmdAlloc.Get(),
                engine.cmdList.Get(), engine.queue.Get(), [&engine] { engine.waitGpu(); },
                rgba16f, glDepth32f, width, height, params, reset, sceneMotion, sceneDepth, motionW, motionH)) {
            inputs.resetHistory();
            return false;
        }
        auto* list = engine.cmdList.Get();
        if (FAILED(engine.cmdAlloc->Reset()) || FAILED(list->Reset(engine.cmdAlloc.Get(), nullptr))) return false;
        ID3D12Resource* inputTextures[] = {inputs.extColorTex.Get(), inputs.extDepthTex.Get(), inputs.extMvecTex.Get()};
        D3D12_RESOURCE_BARRIER inputBarriers[3];
        for (size_t i = 0; i < 3; ++i) inputBarriers[i] = makeTransition(inputTextures[i],
            D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
        list->ResourceBarrier(3, inputBarriers);

        FsrFrame frame;
        frame.deltaMs = params.fgFrameTimeMs;
        frame.nearPlane = params.camNear;
        frame.farPlane = params.camFar;
        frame.verticalFov = params.camFovY;
        std::copy_n(params.camPos, 3, frame.cameraPosition);
        std::copy_n(params.camUp, 3, frame.cameraUp);
        std::copy_n(params.camRight, 3, frame.cameraRight);
        std::copy_n(params.camFwd, 3, frame.cameraForward);
        frame.reset = reset;
        bool generated = false;
        const bool ok = engine.fsr.interpolate(list, inputTextures[0], inputTextures[1], inputTextures[2],
                                               targets.outTex.Get(), frame, generated);
        if (!ok) {
            // Discard any partial SDK commands and application barriers together.
            list->Close();
            inputs.resetHistory();
            return false;
        }
        for (auto& barrier : inputBarriers) std::swap(barrier.Transition.StateBefore, barrier.Transition.StateAfter);
        list->ResourceBarrier(3, inputBarriers);
        if (generated) {
            auto barrier = makeTransition(targets.outTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE);
            list->ResourceBarrier(1, &barrier);
            D3D12_TEXTURE_COPY_LOCATION src = {}, dst = {};
            src.pResource = targets.outTex.Get();
            src.Type = D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX;
            dst.pResource = targets.outReadback.Get();
            dst.Type = D3D12_TEXTURE_COPY_TYPE_PLACED_FOOTPRINT;
            dst.PlacedFootprint.Footprint = {DXGI_FORMAT_R16G16B16A16_FLOAT, width, height, 1, targets.outRowPitch};
            list->CopyTextureRegion(&dst, 0, 0, 0, &src, nullptr);
            std::swap(barrier.Transition.StateBefore, barrier.Transition.StateAfter);
            list->ResourceBarrier(1, &barrier);
        }
        if (FAILED(list->Close())) { inputs.resetHistory(); return false; }
        ID3D12CommandList* lists[] = {list};
        engine.queue->ExecuteCommandLists(1, lists);
        engine.waitGpu();
        inputs.resetPending = false;
        if (generated) {
            auto& host = inputs.hostGenFrames[0];
            const size_t rowElements = static_cast<size_t>(width) * 4;
            host.resize(rowElements * height);
            for (uint32_t y = 0; y < height; ++y) {
                std::memcpy(host.data() + y * rowElements, targets.outReadbackPtr + size_t(y) * targets.outRowPitch,
                            rowElements * sizeof(uint16_t));
            }
            inputs.lastGeneratedCount = 1;
            inputs.lastGeneratedW = width;
            inputs.lastGeneratedH = height;
        }
        return true;
    }
    if (params.upscaler != 0u || !m_impl->dlssFg.available) return false;
    if (m_impl->dx12InFlight) m_impl->waitGpu();
    return m_impl->dlssFg.evaluateExternal(
        m_impl->device.Get(),
        m_impl->hD3d12,
        m_impl->cmdAlloc.Get(),
        m_impl->cmdList.Get(),
        m_impl->queue.Get(),
        [&]() { m_impl->waitGpu(); },
        rgba16f,
        glDepth32f,
        width,
        height,
        params,
        forceReset
    );
}

bool RtxEngine::prepareExternalFrameGenInterop(uint32_t width, uint32_t height, RtxFgExtInteropTargets& outTargets) {
    outTargets = RtxFgExtInteropTargets{};
    if (!m_impl || !m_impl->available || !m_impl->dlssFg.available ||
        m_impl->interopFailed || m_impl->fgInteropFailed ||
        !m_impl->fgCmdAlloc || !m_impl->fgCmdList ||
        width < 64u || height < 64u) {
        return false;
    }
    if (!m_impl->ensureInteropFence()) return false;

    const uint32_t genSlots = static_cast<uint32_t>(std::clamp(
        m_impl->dlssFg.maxMultiplier - 1, 1, static_cast<int>(kRtxFgMaxGenFrames)));

    // Only call ensureFeature/waitGpu when feature dimensions change (0 stalls on steady frames!)
    const bool needFeature = (m_impl->dlssFg.curDisplayW != width || m_impl->dlssFg.curDisplayH != height ||
                              m_impl->dlssFg.curRenderW != width || m_impl->dlssFg.curRenderH != height ||
                              m_impl->dlssFg.curDynRes || !m_impl->dlssFg.backbufferTex);
    if (needFeature) {
        if (m_impl->dx12InFlight) m_impl->waitGpu();
        if (!m_impl->dlssFg.ensureFeature(
                m_impl->device.Get(), m_impl->hD3d12,
                m_impl->cmdAlloc.Get(), m_impl->cmdList.Get(), m_impl->queue.Get(),
                [&]() { m_impl->waitGpu(); },
                width, height, width, height)) {
            return false;
        }
    }
    if (!m_impl->dlssFg.ensureExternalMvecResources(m_impl->device.Get(), width, height)) {
        return false;
    }

    auto* extCol = m_impl->ensureSharedTexSingle(
        m_impl->interopFgExtColor, width, height,
        DXGI_FORMAT_R16G16B16A16_FLOAT, D3D12_RESOURCE_FLAG_ALLOW_RENDER_TARGET, m_impl->fgInteropFailed);
    auto* extDep = m_impl->ensureSharedTexSingle(
        m_impl->interopFgExtDepth, width, height,
        DXGI_FORMAT_R32_FLOAT, D3D12_RESOURCE_FLAG_ALLOW_RENDER_TARGET, m_impl->fgInteropFailed);
    if (!extCol || !extDep) return false;

    for (uint32_t i = 0u; i < genSlots; ++i) {
        auto* gSlot = m_impl->ensureSharedTexSingle(
            m_impl->interopFgGenOut[i], width, height,
            DXGI_FORMAT_R16G16B16A16_FLOAT, D3D12_RESOURCE_FLAG_NONE, m_impl->fgInteropFailed);
        if (!gSlot) return false;
        outTargets.genOut[i] = gSlot->toExport();
    }
    outTargets.extColor = extCol->toExport();
    outTargets.extDepth = extDep->toExport();
    outTargets.genOutCount = genSlots;
    outTargets.fenceNtHandle = m_impl->interopFenceHandle;
    outTargets.fenceGen = m_impl->interopFenceGen;
    outTargets.glToDxFenceNtHandle = m_impl->glToDxFenceHandle;
    outTargets.glToDxFenceGen = m_impl->glToDxFenceGen;
    outTargets.valid = true;
    return true;
}

bool RtxEngine::evaluateExternalFrameGenZeroCopy(
    uint32_t width,
    uint32_t height,
    const RtxFrameParams& params,
    bool forceReset,
    uint64_t glReadyFenceVal,
    uint64_t& outDxDoneFenceVal,
    uint32_t& outGenCount
) {
    outDxDoneFenceVal = 0ull;
    outGenCount = 0u;
    if (!m_impl || !m_impl->available || !m_impl->dlssFg.available ||
        m_impl->interopFailed || m_impl->fgInteropFailed ||
        !m_impl->fgCmdAlloc || !m_impl->fgCmdList || !m_impl->interopFence) {
        return false;
    }
    if (!m_impl->interopFgExtColor.tex || !m_impl->interopFgExtDepth.tex ||
        m_impl->interopFgExtColor.w != width || m_impl->interopFgExtColor.h != height ||
        m_impl->interopFgExtDepth.w != width || m_impl->interopFgExtDepth.h != height) {
        return false;
    }
    const uint32_t genSlots = static_cast<uint32_t>(std::clamp(
        m_impl->dlssFg.maxMultiplier - 1, 1, static_cast<int>(kRtxFgMaxGenFrames)));
    ID3D12Resource* genPtrs[kRtxFgMaxGenFrames] = {};
    for (uint32_t i = 0u; i < genSlots; ++i) {
        if (!m_impl->interopFgGenOut[i].tex ||
            m_impl->interopFgGenOut[i].w != width || m_impl->interopFgGenOut[i].h != height) {
            return false;
        }
        genPtrs[i] = m_impl->interopFgGenOut[i].tex.Get();
    }

    // Wait ONLY for the PREVIOUS frame's FG command list (already finished!), NOT current frame's in-flight DXR!
    m_impl->waitFgCmdDone();

    // Reuse exact RTX per-vertex / per-instance motion vectors in Full-Viewport FG whenever RTX rendered THIS exact frame!
    ID3D12Resource* rtxMvTex = nullptr;
    ID3D12Resource* rtxCdTex = nullptr;
    uint32_t rtxMvW = 0u, rtxMvH = 0u;
    if (m_impl->lastRtxMvecValid && m_impl->activeRtSlot >= 0) {
        const auto& rt = m_impl->rtSlots[m_impl->activeRtSlot];
        if (rt.motionVecTex && rt.compDepthTex && rt.w > 0u && rt.h > 0u) {
            bool vpMatch = true;
            for (int mi = 0; mi < 16; ++mi) {
                if (std::fabs(params.viewProj[mi] - m_impl->lastRtxMvecVp[mi]) > 1e-4f) {
                    vpMatch = false;
                    break;
                }
            }
            if (vpMatch) {
                rtxMvTex = rt.motionVecTex.Get();
                rtxCdTex = rt.compDepthTex.Get();
                rtxMvW = rt.w;
                rtxMvH = rt.h;
            }
        }
    }

    const uint64_t waitVal = std::max(glReadyFenceVal, m_impl->pendingGlInteropFenceVal.load(std::memory_order_acquire));
    const uint64_t dxDone = m_impl->interopFenceVal.fetch_add(1, std::memory_order_acq_rel) + 1;
    RtxFrameParams extParams = params;
    extParams.fgFillBgOnMiss = false;
    bool ok = m_impl->dlssFg.evaluateMultiFrameZeroCopy(
        m_impl->device.Get(),
        m_impl->fgCmdAlloc.Get(),
        m_impl->fgCmdList.Get(),
        m_impl->queue.Get(),
        m_impl->glToDxFence.Get(),
        waitVal,
        m_impl->interopFence.Get(),
        dxDone,
        m_impl->interopFgExtColor.tex.Get(), D3D12_RESOURCE_STATE_COMMON, width, height,
        m_impl->interopFgExtDepth.tex.Get(), D3D12_RESOURCE_STATE_COMMON,
        m_impl->interopFgExtDepth.tex.Get(), D3D12_RESOURCE_STATE_COMMON,
        nullptr, D3D12_RESOURCE_STATE_UNORDERED_ACCESS,
        genPtrs, genSlots,
        width, height,
        width, height,
        extParams,
        0.0f, 0.0f,
        extParams.dlssFgMultiplier,
        forceReset,
        true,
        outGenCount,
        rtxMvTex,
        rtxCdTex,
        rtxMvW,
        rtxMvH
    );
    if (!ok) {
        return false;
    }
    const uint64_t fv = ++m_impl->fenceVal;
    m_impl->queue->Signal(m_impl->fence.Get(), fv);
    m_impl->fgInFlightFenceVal = fv;
    m_impl->dx12InFlight = true;
    outDxDoneFenceVal = dxDone;
    return true;
}
bool RtxEngine::evaluateViewerCompositedFrameGen(
    void* compositedHdrTexD3d12,
    uint32_t width,
    uint32_t height,
    const RtxFrameParams& params,
    uint32_t requestedMult,
    bool forceReset,
    RtxInteropFrame& outFrame
) {
    outFrame.fgGenCount = 0u;
    if (!m_impl || !m_impl->available || !m_impl->dlssFg.available ||
        !compositedHdrTexD3d12 || width < 64u || height < 64u || requestedMult < 2u ||
        m_impl->interopFailed || m_impl->fgInteropFailed ||
        !m_impl->fgCmdAlloc || !m_impl->fgCmdList) {
        return false;
    }
    const auto& rt = m_impl->rtSlots[m_impl->activeRtSlot];
    if (!rt.compDepthTex || !rt.ndcDepthTex || !rt.motionVecTex || rt.w == 0u || rt.h == 0u) {
        return false;
    }
    if (!m_impl->ensureInteropFence()) return false;

    const uint32_t clampedMult = static_cast<uint32_t>(std::clamp<int>(
        static_cast<int>(requestedMult), 2, std::max(m_impl->dlssFg.maxMultiplier, 2)));
    const uint32_t neededGen = std::min(clampedMult - 1u, kRtxFgMaxGenFrames);

    // Only drain GPU if DLSS-G feature needs initial creation or resolution change.
    if (!m_impl->dlssFg.fgHandle ||
        m_impl->dlssFg.curDisplayW != width || m_impl->dlssFg.curDisplayH != height ||
        m_impl->dlssFg.curRenderW != rt.w || m_impl->dlssFg.curRenderH != rt.h) {
        if (m_impl->dx12InFlight) m_impl->waitGpu();
    }
    if (!m_impl->dlssFg.ensureFeature(
            m_impl->device.Get(), m_impl->hD3d12,
            m_impl->cmdAlloc.Get(), m_impl->cmdList.Get(), m_impl->queue.Get(),
            [&]() { m_impl->waitGpu(); },
            rt.w, rt.h, width, height)) {
        return false;
    }

    ID3D12Resource* genPtrs[kRtxFgMaxGenFrames] = {};
    for (uint32_t gi = 0u; gi < neededGen; ++gi) {
        auto* slot = m_impl->ensureSharedTexSingle(
            m_impl->interopFgGenOut[gi], width, height,
            DXGI_FORMAT_R16G16B16A16_FLOAT, D3D12_RESOURCE_FLAG_NONE, m_impl->fgInteropFailed);
        if (!slot || !slot->tex) return false;
        genPtrs[gi] = slot->tex.Get();
    }

    m_impl->waitFgCmdDone();
    RtxFrameParams fgParams = params;
    fgParams.fgFillBgOnMiss = false;
    const uint64_t dxDone = m_impl->interopFenceVal.fetch_add(1, std::memory_order_acq_rel) + 1;
    uint32_t zcGenCount = 0u;
    bool ok = m_impl->dlssFg.evaluateMultiFrameZeroCopy(
        m_impl->device.Get(),
        m_impl->fgCmdAlloc.Get(),
        m_impl->fgCmdList.Get(),
        m_impl->queue.Get(),
        m_impl->glToDxFence.Get(),
        0ull,
        m_impl->interopFence.Get(),
        dxDone,
        static_cast<ID3D12Resource*>(compositedHdrTexD3d12),
        D3D12_RESOURCE_STATE_COMMON,
        width, height,
        rt.compDepthTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS,
        rt.ndcDepthTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS,
        rt.motionVecTex.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS,
        genPtrs, neededGen,
        rt.w, rt.h,
        width, height,
        fgParams,
        -m_impl->compDepthJitterX, -m_impl->compDepthJitterY,
        clampedMult,
        forceReset,
        false,
        zcGenCount
    );
    if (!ok) {
        m_impl->queue->Signal(m_impl->interopFence.Get(), dxDone);
        return false;
    }
    const uint64_t fv = ++m_impl->fenceVal;
    m_impl->queue->Signal(m_impl->fence.Get(), fv);
    m_impl->fgInFlightFenceVal = fv;
    m_impl->dx12InFlight = true;
    outFrame.dx12DoneFenceVal = dxDone;
    outFrame.fgGenCount = zcGenCount;
    for (uint32_t gi = 0u; gi < zcGenCount; ++gi) {
        outFrame.fgGen[gi] = m_impl->interopFgGenOut[gi].toExport();
    }
    return true;
}
uint32_t RtxEngine::sampleCount() const { return m_impl ? m_impl->sampleIdx : 0u; }

bool RtxEngine::isZeroCopyInteropSupported() const {
    return m_impl && m_impl->available && !m_impl->interopFailed && m_impl->ensureInteropFence();
}

uint64_t RtxEngine::reserveInteropFenceValue() {
    if (!m_impl || !m_impl->available) return 0ull;
    return m_impl->glToDxFenceVal.fetch_add(1, std::memory_order_acq_rel) + 1;
}

void RtxEngine::markInteropGlSignaled(uint64_t val, uint64_t colorGen, uint64_t depthGen, uint64_t volGen) {
    if (!m_impl || val == 0ull) return;
    uint64_t prev = m_impl->pendingGlInteropFenceVal.load(std::memory_order_acquire);
    while (val > prev && !m_impl->pendingGlInteropFenceVal.compare_exchange_weak(prev, val, std::memory_order_acq_rel, std::memory_order_acquire)) {}
    auto stampSlot = [&](Impl::SharedTexSlot& slot, uint64_t gen, bool matchAll) {
        if (matchAll || (gen != 0ull && slot.generation == gen)) {
            uint64_t cur = slot.lastGlReadFenceVal.load(std::memory_order_acquire);
            while (val > cur && !slot.lastGlReadFenceVal.compare_exchange_weak(cur, val, std::memory_order_acq_rel, std::memory_order_acquire)) {}
        }
    };
    const bool stampAll = (colorGen == 0ull && depthGen == 0ull && volGen == 0ull);
    for (int i = 0; i < 2; ++i) {
        stampSlot(m_impl->interopColorSlots[i], colorGen, stampAll);
        stampSlot(m_impl->interopDepthSlots[i], depthGen, stampAll);
        stampSlot(m_impl->interopVolSlots[i], volGen, stampAll);
    }
}

bool RtxEngine::viewerGeometry(uint64_t* addresses) const {
    if (!m_impl || !addresses) return false;
    ID3D12Resource* resources[] = {m_impl->tlasBuf.Get(), m_impl->instanceFirstTriBuf.Get(),
        m_impl->triMatBuf.Get(), m_impl->ibBuf.Get(), m_impl->vbBuf.Get()};
    for (int i=0; i<5; ++i) {
        if (!resources[i]) return false;
        addresses[i]=resources[i]->GetGPUVirtualAddress();
    }
    return true;
}

uint32_t RtxEngine::uploadedVertexCount() const {
    return m_impl && m_impl->hasScene ? m_impl->totalVertCount : 0u;
}

bool RtxEngine::bindViewerVertexPages(void* commandList, uint32_t rootSlot) const {
    if (!m_impl || !m_impl->hasScene || !m_impl->descHeap || !commandList) return false;
    auto* list = static_cast<ID3D12GraphicsCommandList*>(commandList);
    ID3D12DescriptorHeap* heap = m_impl->descHeap.Get();
    list->SetDescriptorHeaps(1, &heap);
    list->SetComputeRootDescriptorTable(rootSlot, m_impl->gpuHandle(kDescVertexPages));
    return true;
}

void* RtxEngine::viewerQueue(){return m_impl->queue.Get();}
void RtxEngine::waitInteropDx12Done() {
    if (m_impl) m_impl->waitGpu();
}

void RtxEngine::getCompDepthJitter(float& outX, float& outY) const {
    if (m_impl) {
        outX = m_impl->compDepthJitterX;
        outY = m_impl->compDepthJitterY;
    } else {
        outX = 0.0f;
        outY = 0.0f;
    }
}

bool RtxEngine::renderFrame(
    const RtxFrameParams& params,
    const std::vector<RtxLight>& lights,
    uint32_t displayWidth,
    uint32_t displayHeight,
    uint32_t renderWidthOverride,
    uint32_t renderHeightOverride,
    const uint16_t*& outRgba16f,
    uint32_t& outColorW,
    uint32_t& outColorH,
    const float*& outDepth32f,
    uint32_t& outDepthW,
    uint32_t& outDepthH,
    const uint16_t** outVolFogRgba16f,
    uint32_t* outVolW,
    uint32_t* outVolH,
    RtxInteropFrame* outInterop
) {
    return m_impl->renderFrame(
        params, lights,
        displayWidth, displayHeight,
        renderWidthOverride, renderHeightOverride,
        outRgba16f, outColorW, outColorH,
        outDepth32f, outDepthW, outDepthH,
        outVolFogRgba16f, outVolW, outVolH,
        outInterop
    );
}

} // namespace reatoon_rtx
