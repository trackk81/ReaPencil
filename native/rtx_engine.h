#pragma once

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <memory>
#include <string>
#include <vector>

namespace reatoon_rtx {

// CPU layout shared with rtx_vertex_pages.hlsli. Each backing buffer holds two pages.
// Each SRV addresses at most 1.75 GiB, even if the backing resource exceeds 4 GiB.
constexpr uint32_t kVertexPageSize = 1u << 26;
constexpr uint32_t kVertexPageCount = 4u;
constexpr uint32_t kMaxSceneVertices = kVertexPageSize * kVertexPageCount;

inline uint32_t packOctNormal(float nx, float ny, float nz) {
    float l1 = std::fabs(nx) + std::fabs(ny) + std::fabs(nz);
    float ox = 0.0f, oy = 1.0f;
    if (l1 > 1e-8f) {
        float inv = 1.0f / l1;
        ox = nx * inv;
        oy = ny * inv;
        if (nz < 0.0f) {
            float tx = (1.0f - std::fabs(oy)) * (ox >= 0.0f ? 1.0f : -1.0f);
            float ty = (1.0f - std::fabs(ox)) * (oy >= 0.0f ? 1.0f : -1.0f);
            ox = tx;
            oy = ty;
        }
    }
    int ix = static_cast<int>(ox * 32767.0f + (ox >= 0.0f ? 0.5f : -0.5f));
    int iy = static_cast<int>(oy * 32767.0f + (oy >= 0.0f ? 0.5f : -0.5f));
    if (ix < -32767) ix = -32767; else if (ix > 32767) ix = 32767;
    if (iy < -32767) iy = -32767; else if (iy > 32767) iy = 32767;
    return (static_cast<uint32_t>(static_cast<uint16_t>(static_cast<int16_t>(ix)))) |
           (static_cast<uint32_t>(static_cast<uint16_t>(static_cast<int16_t>(iy))) << 16u);
}

inline uint16_t floatToHalfBits(float v) {
    uint32_t f = 0;
    std::memcpy(&f, &v, 4);
    uint32_t sign = (f >> 16) & 0x8000u;
    int32_t exp = static_cast<int32_t>((f >> 23) & 0xFFu) - 127 + 15;
    uint32_t mant = f & 0x007FFFFFu;
    if (exp <= 0) {
        if (exp < -10) return static_cast<uint16_t>(sign);
        mant = (mant | 0x00800000u) >> (1 - exp);
        return static_cast<uint16_t>(sign | ((mant + 0x00001000u) >> 13));
    }
    if (exp >= 31) return static_cast<uint16_t>(sign | 0x7BFFu);
    uint32_t h = (static_cast<uint32_t>(exp) << 10) + ((mant + 0x00001000u) >> 13);
    if (h >= 0x7C00u) h = 0x7BFFu;
    return static_cast<uint16_t>(sign | h);
}

inline uint32_t packHalf2(float a, float b) {
    return static_cast<uint32_t>(floatToHalfBits(a)) | (static_cast<uint32_t>(floatToHalfBits(b)) << 16u);
}

struct RtxVertex {
    float pos[3];
    uint32_t octNormal;  // Octahedral SNORM16x2 unit normal (<0.002 deg error)
    float uv[2];
    uint32_t uv1Half2;   // FP16x2 secondary UV1
    inline void setNormal(float x, float y, float z) { octNormal = packOctNormal(x, y, z); }
    inline void setUv1(float u, float v) { uv1Half2 = packHalf2(u, v); }
};
static_assert(sizeof(RtxVertex) == 28, "RtxVertex must be 28 bytes");

struct RtxMaterial {
    float baseColor[3];
    float baseWeight;
    float specColor[3];
    float specWeight;
    float specRoughness;
    float specIOR;
    float metalness;
    float diffRoughness;
    float coatColor[3];
    float coatWeight;
    float coatRoughness;
    float coatIOR;
    float sssWeight;
    float transmission;
    float sssColor[3];
    float opacity;
    float emissionColor[3];
    float emissionWeight;
    int32_t baseTexIdx;
    int32_t pbrTexIdx;
    int32_t opacityTexIdx;
    int32_t normalTexIdx;
    int32_t emissionTexIdx;
    uint32_t flags;        // bit0=alphaCutout, bit1=arnoldOwned, bit2=hasNormalTex, bit3=unlitEmission, bit4=baseUsesUv1, bit5=detailUsesUv1, bit6=thinWalled
    float normalStrength;
    int32_t detailTexIdx;
    uint32_t detailBlendMode;
    float detailAlpha;
    float transExtraRough;
    float transDepth;
    float transColor[3];
    float transScatterAniso;
    float transScatter[3];
    float sssScale;
    float sssRadius[3];
    float sssAniso;
    int32_t sssTexIdx;
    int32_t transTexIdx;
    uint32_t sssType;      // 0=diffusion, 1=randomwalk, 2=randomwalk_v2
    int32_t coatTexIdx;    // optional UV coat weight map (-1 = none)
    uint32_t projLayerStart; // start index in gProjLayers (t11)
    uint32_t projLayerCount; // number of world-space projection / post-proj layers
    int32_t transProjLayer;  // direct index into gProjLayers for transmission weight (-1 = none)
    float thinFilmThickness; // Arnold thinFilmThickness in nm (0 = disabled)
    float thinFilmIOR;       // Arnold thinFilmIOR (default 1.5)
    float transDispersion;   // Arnold transmissionDispersion (Abbe number Vd; 0 = disabled)
    float pad2;
    int32_t oslBindingIdx = -1;   // Index into gOslBindings (-1 = none)
};
static_assert(sizeof(RtxMaterial) == 256, "RtxMaterial size mismatch");

// General Arnold OSL GPU VM bytecode / probe / stage / binding structs (must match rtx_osl_eval.hlsl)
struct RtxOslInstr {
    uint32_t opDst;
    uint32_t a;
    uint32_t b;
    uint32_t c;
};
static_assert(sizeof(RtxOslInstr) == 16, "RtxOslInstr size mismatch");

struct RtxOslProbe {
    uint32_t type;             // 0=AO, 1=Curvature
    uint32_t flags;            // AO: bit0=customN, bit1=invertN, bit2=selfOnly | Curv: bits0..1=out, bit2=selfOnly
    uint32_t samples;
    uint32_t targetParamSlot;
    float param0[4];
    float param1[4];
    float colorWhite[4];
    float colorBlack[4];
};
static_assert(sizeof(RtxOslProbe) == 80, "RtxOslProbe size mismatch");

struct RtxOslStage {
    uint32_t instrStart;
    uint32_t instrCount;
    uint32_t constStart;
    uint32_t paramStart;
    uint32_t probeStart;
    uint32_t probeCount;
    uint32_t mode;             // 0=channelDriver, 1=mixEmissiveOverlay, 2=mixLitOverlay
    uint32_t flags;            // bit0=normalIsWorldSpace, bit1=mixUsesLum
    uint32_t outRegs0;
    uint32_t outRegs1;
    uint32_t busInPacked0;
    uint32_t busInPacked1;
    float overlayColor[4];
    float overlayPbr[4];
};
static_assert(sizeof(RtxOslStage) == 80, "RtxOslStage size mismatch");

struct RtxOslBinding {
    uint32_t stageStart;
    uint32_t stageCount;
    uint32_t flags;
    uint32_t pad;
};
static_assert(sizeof(RtxOslBinding) == 16, "RtxOslBinding size mismatch");

struct RtxWorldProjLayer {
    float worldToProjUv[16]; // row-major 4x4 (place3dTexture worldInverseMatrix * planar * optional p2d)
    float color[3];          // constant RGB (used when colorTexIdx < 0)
    float alpha;             // scalar alpha multiplier
    int32_t colorTexIdx;     // optional UV texture for layer color (-1 = use color[3])
    int32_t projTexIdx;      // 3D-projected 2D texture (-1 = pure UV layer in post-proj stack)
    int32_t uvMaskTexIdx;    // optional UV mask multiplied with projected alpha (-1 = none)
    uint32_t flags;          // bits 0..3: blendMode, bit4: projIsAlpha, bit5: clampOutside, bit6: invertProj,
                             // bits 8..9: targetChannel (0=baseColor, 1=coat, 2=transmission, 3=specular),
                             // bit 10: uvMaskIsAlpha
    float outsideVal;        // scalar value outside [0,1] when clampOutside is set
    float pad[3];
};
static_assert(sizeof(RtxWorldProjLayer) == 112, "RtxWorldProjLayer size mismatch");

// Per-material Arnold aiToon / layered aiLayerRgba / Maya Lambert / surfaceShader data (t13, 1:1 with gMaterials)
struct RtxToonData {
    int32_t toonMode;              // 0=aiToon, 1=layered_aiLayerRgba/lambert, 2=PBR(unused), 3=surfaceShader/unlit
    int32_t shadowInvert;
    int32_t highlightSource;       // 0=spec, 1=litMask, 2=flat, 3=projTex.r
    int32_t opacitySource;         // 0=opaque, 1=opacityTex.r, 2=projTex.a
    int32_t projTarget;            // 0=none, 1=color/alpha, 2=roughness
    int32_t clampOutput;
    int32_t isTransparent;
    int32_t shadowTexIdx;
    int32_t baseRampTexIdx;
    int32_t specRampTexIdx;
    int32_t shadowFacingTexIdx;
    int32_t highlightFacingTexIdx;
    int32_t highlightTexIdx;
    int32_t projTexIdx;
    float shadowMix;
    float indirectDiffuse;
    float shadowColor[3];
    float specAnisotropy;
    float specRotation;
    float highlightMix;
    float rimWeight;
    float rimWidth;
    float rimColor[3];
    float rimTint;
    float projMatrix[16];          // row-major 4x4 projection matrix
};
static_assert(sizeof(RtxToonData) == 176, "RtxToonData size mismatch");

struct RtxLight {
    float pos[3];
    uint32_t type;         // 0=dir, 1=point, 2=spot, 3=quadArea
    float dir[3];
    uint32_t flags;        // bit0=emitDiff, bit1=emitSpec, bit2=normalize, bit3=castShadows, bit4=castVolShadows
    float colorInt[3];
    float radius;
    float extra[4];
    float axisU[3];
    float diffScale;
    float axisV[3];
    float specScale;
    float decay[4];        // aiLightDecay: nearStart, nearEnd, farStart, farEnd (end<=start disabled)
    float volumeScale;     // Arnold aiVolume contribution multiplier (default 1.0)
    float indirectScale;   // Arnold aiIndirect contribution multiplier for bounce > 0 (default 1.0)
    int32_t goboTexIdx;    // bindless gTextures[] index for Arnold aiGobo slidemap (-1 = none)
    float goboDensity;     // Arnold aiGobo density (0 = full slidemap, 1 = black)
    uint32_t blockerMaskLo; // bitmask of attached aiLightBlocker indices 0..31
    uint32_t blockerMaskHi; // bitmask of attached aiLightBlocker indices 32..63
    float shadowDensity;    // Arnold aiShadowDensity (0=no shadow, 1=full opaque shadow)
    uint32_t quadShapePacked; // low16=aiRoundness (UNORM16), high16=aiSoftEdge (UNORM16)
};
static_assert(sizeof(RtxLight) == 144, "RtxLight size mismatch");

struct RtxLightBlocker {
    float worldToLocal[16]; // Maya worldMatrix.inverse() (row-major in memory -> column-major mul in HLSL)
    uint32_t geomType;      // 0=box, 1=sphere, 2=plane, 3=cylinder
    float density;          // >0 blocks inside/hit; <0 inverted (allows light ONLY inside/hit)
    float ramp;             // gradient ramp (0..1)
    float roundness;        // corner roundness (0..1)
    float widthEdge;        // X edge softness (0..1)
    float heightEdge;       // Y edge softness (0..1)
    uint32_t rampAxis;      // 0=X, 1=Y, 2=Z
    uint32_t pad;
};
static_assert(sizeof(RtxLightBlocker) == 96, "RtxLightBlocker size mismatch");

struct RtxMeshLightTri {
    float p0[3];            // world-space vertex 0
    float cdf;              // cumulative area probability in (0, 1]
    float p1[3];            // world-space vertex 1
    float area;             // exact triangle area
    float p2[3];            // world-space vertex 2
    uint32_t lightIdx;      // owning gLights[] index
    uint32_t uv0;           // packed half2(u0, v0)
    uint32_t uv1;           // packed half2(u1, v1)
    uint32_t uv2;           // packed half2(u2, v2)
    uint32_t pad;
};
static_assert(sizeof(RtxMeshLightTri) == 64, "RtxMeshLightTri size mismatch");

constexpr int32_t kUdimTexIdBase = 2048;
constexpr uint32_t kMaxUdimSets = 512u;
constexpr uint32_t kMaxUdimTileEntries = 8192u;

struct RtxUdimSet {
    int32_t minU;           // minimum UDIM tile U index (0..9)
    int32_t minV;           // minimum UDIM tile V index (>=0)
    int32_t cols;           // tile grid width (U extent)
    int32_t rows;           // tile grid height (V extent)
    uint32_t tableOffset;   // start offset in gUdimTileMap (t16)
    int32_t fallbackTexIdx; // fallback bindless texture ID (< 2048) or -1
    uint32_t flags;         // reserved
    uint32_t pad;
};
static_assert(sizeof(RtxUdimSet) == 32, "RtxUdimSet size mismatch");

struct RtxTextureUpload {
    int width = 0;
    int height = 0;
    bool isFloat = false;               // true=RGBA16F/RGBA32F, false=RGBA8_UNORM
    uint64_t revision = 0;              // non-zero cache key; unchanged slots skip GPU re-upload!
    const uint8_t* rgba8 = nullptr;     // size = width * height * 4
    const float* rgba32f = nullptr;     // size = width * height * 4
    const uint16_t* rgba16f = nullptr;  // optional pre-converted FP16 RGBA (size = width * height * 4)
};

struct RtxTriMatPatch {
    uint32_t firstTri = 0;
    std::vector<uint32_t> triMats;
};

struct RtxVertRange {
    uint32_t firstVert = 0;
    uint32_t vertCount = 0;
};

template<typename T>
struct RtxInputSpan {
    const T* ptr = nullptr;
    size_t count = 0;
    const T* data() const { return ptr; }
    size_t size() const { return count; }
    const T& operator[](size_t i) const { return ptr[i]; }
    bool empty() const { return !count; }
};

struct RtxGeometryGroup {
    std::vector<RtxVertex> vertices;
    std::vector<uint32_t> opaqueIndices;      // triangle indices (3*N)
    std::vector<uint32_t> opaqueTriMats;      // material index per opaque triangle
    std::vector<uint32_t> nonOpaqueIndices;   // alpha-cutout or transparent glass triangles
    std::vector<uint32_t> nonOpaqueTriMats;   // material index per non-opaque triangle

    // A Live snapshot is immutable. Keep the mapped owner alive across moves
    // and material patches; only topology edits require private vertex storage.
    struct Snapshot {
        std::shared_ptr<const uint8_t> owner;
        RtxInputSpan<RtxVertex> vertices;
        RtxInputSpan<uint32_t> opaque, transparent;
    };
    Snapshot snapshot;
    RtxInputSpan<RtxVertex> sourceVertices() const {
        if (snapshot.owner) return snapshot.vertices;
        return {vertices.data(), vertices.size()};
    }
    RtxInputSpan<uint32_t> sourceIndices(bool opaque) const {
        if (snapshot.owner) return opaque ? snapshot.opaque : snapshot.transparent;
        const auto& ids = opaque ? opaqueIndices : nonOpaqueIndices;
        return {ids.data(), ids.size()};
    }
    void useSnapshot(const Snapshot& data) {
        snapshot = data;
        std::vector<RtxVertex>().swap(vertices);
        std::vector<uint32_t>().swap(opaqueIndices);
        std::vector<uint32_t>().swap(nonOpaqueIndices);
    }
    void materialize() {
        if (!snapshot.owner) return;
        auto copy = [](auto& dst, auto view) {
            dst.resize(view.size());
            if (view.size()) std::memcpy(dst.data(), view.data(), view.size()*sizeof(*view.data()));
        };
        copy(vertices, snapshot.vertices);
        copy(opaqueIndices, snapshot.opaque);
        copy(nonOpaqueIndices, snapshot.transparent);
        snapshot = {};
    }
};

struct RtxInstanceMesh {
    // Local-space prototype geometry (built once into 1 shared PREFER_FAST_TRACE BLAS per opaque/non-opaque part)
    RtxGeometryGroup geom;
    // Optional zero-copy borrow of external proxy geometry (avoids duplicating GBs of proxy RAM!)
    const RtxGeometryGroup* extGeom = nullptr;
    uint32_t extMatBase = 0u;
};

struct RtxInstanceDesc {
    uint32_t meshIdx = 0;         // Index into RtxSceneUpload::instanceMeshes
    float transform[12] = {       // Row-major 3x4 Object-to-World matrix (DXR layout)
        1.0f, 0.0f, 0.0f, 0.0f,
        0.0f, 1.0f, 0.0f, 0.0f,
        0.0f, 0.0f, 1.0f, 0.0f
    };
    uint8_t instanceMask = 0x03;  // 0x03=both, 0x02=shadowOnly, 0x01=primaryOnly
    int32_t overrideMatIdx = -1;  // -1 = per-triangle gTriMat; >=0 = override all triangles of this instance
};

struct RtxSceneUpload {
    // Static visibility groups (PREFER_FAST_TRACE BLAS, built once):
    //   group 0: mask 0x03 (primaryVisibility=1 && castsShadows=1)
    //   group 1: mask 0x02 (primaryVisibility=0 && castsShadows=1, e.g. shadow blockers)
    //   group 2: mask 0x01 (primaryVisibility=1 && castsShadows=0)
    RtxGeometryGroup groupBoth;
    RtxGeometryGroup groupShadowOnly;
    RtxGeometryGroup groupPrimaryOnly;
    // Dynamic/Deforming visibility groups (ALLOW_UPDATE BLAS -> ~0.5ms GPU In-Place Refit!):
    RtxGeometryGroup dynGroupBoth;
    RtxGeometryGroup dynGroupShadowOnly;
    RtxGeometryGroup dynGroupPrimaryOnly;
    // Hardware DXR 1.1 Instanced Prototype Assets & Instances (aiStandIn / gpuCache / USD / MASH Instancer!)
    std::vector<RtxInstanceMesh> instanceMeshes;
    std::vector<RtxInstanceDesc> instances;
    std::vector<RtxMaterial> materials;
    std::vector<RtxTextureUpload> textures;
};

struct RtxFrameParams {
    float invViewProj[16];
    float invViewProjRel[16];      // Camera-relative inv(proj) * camRotScale (FP64-derived, zero camPos cancellation!)
    float viewProj[16];
    float viewMatrix[16];          // Row-major world-to-view (Maya MMatrix) for DLSS-RR
    float projMatrix[16];          // Row-major D3D12-NDC view-to-clip for DLSS-RR
    float skyInvRot[16];
    float camPos[3];
    float camWorldOrigin[3] = {};  // Exact FP64 viewMtx.inverse() translation for camera-relative unprojection
    bool hasInvViewProjRel = false;
    float skyColorTint[3];
    float skyIntensity = 0.0f;
    float skyDiffScale = 1.0f;
    float skySpecScale = 1.0f;
    uint32_t skyCameraVis = 0;
    uint32_t onlyArnoldPrimary = 0;
    uint32_t maxBounces = 5;
    uint32_t maxDiffDepth = 1;
    uint32_t maxSpecDepth = 1;
    uint32_t maxTransDepth = 8;
    uint32_t maxVolumeDepth = 0;
    uint32_t sppThisFrame = 2;
    float indirectClamp = 12.0f;
    bool enableDenoise = true;
    uint32_t denoiseMode = 3;      // 0=Off, 1=GPU A-Trous, 2=Hybrid (GPU A-Trous + Intel OIDN AI), 3=NVIDIA DLSS Ray Reconstruction
    uint32_t upscaler = 0;         // 0=NVIDIA DLSS, 1=AMD FSR, 2=Intel XeSS
    uint32_t dlssMode = 0;         // 0=Off, 1=DLAA(100%), 2=Quality(67%), 3=Balanced(58%), 4=Performance(50%), 5=UltraPerf(33%)
    bool inInteraction = false;    // true while camera/object dragging -> always use fast GPU A-Trous / 1-spp RR
    uint32_t orbitBoostMode = 1;   // 0=Off (full quality), 1=Fast Orbit (fast rays, 0 extra VRAM), 2=Hybrid 120fps (Fast Orbit + Async 3D Reprojection)
    uint32_t targetSamples = 256;
    bool forceResetAccum = false;
    bool hasViewProjMatrices = false;
    // Real-time Atmospheric Volumetric Fog (aiAtmosphereVolume / aiFog / ReaPencil Override)
    uint32_t volFogMode = 0;          // 0=Off, 1=AtmosphereVolume, 2=HeightFog (aiFog)
    float volFogDensity = 0.0f;
    float volFogAniso = 0.0f;
    float volFogAtten = 0.0f;
    float volFogColor[3] = { 1.0f, 1.0f, 1.0f };
    float volFogMaxDist = 250.0f;
    float volFogAttenColor[3] = { 1.0f, 1.0f, 1.0f };
    float volFogHeight = 5.0f;
    float volFogGroundPt[3] = { 0.0f, 0.0f, 0.0f };
    float volFogAffectCam = 1.0f;
    float volFogGroundN[3] = { 0.0f, 1.0f, 0.0f };
    uint32_t volFogSamples = 4;
    float skyVolumeScale = 0.0f;
    uint32_t lightLinkObjCount = 0;   // 0=off (all lights illuminate all objects); >0=per-obj 256-bit mask in gLightLinkMasks
    uint32_t lightBlockerCount = 0;   // number of active aiLightBlocker entries in gLightBlockers (0..64)
    // NVIDIA DLSS Frame Generation (Playback-only Multi Frame Generation)
    uint32_t waveMode = 0;
    double waveTime = 0;
    uint64_t waveLighting = 0;
    uint64_t playbackImageKey = 0; // Validated camera, timeline, lights and scene revisions
    bool fullPlaybackQuality = false; // Preserve ray budgets while keeping temporal motion handling.
    bool inPlayback = false;          // true during Maya timeline playback
    uint32_t dlssFgMultiplier = 1;    // 1=Off, 2..6=total frame multiplier (generates M-1 intermediate frames)
    bool dlssFgReset = false;         // true on playback start / loop wrap / scrub jump / discontinuity
    float fgFrameTimeMs = 16.667f;    // Time between real viewport playback frames.
    uint64_t cameraViewId = 0;        // Changes on Maya panel, camera DAG instance or projection type switch.
    bool fgUseSceneMotion = false;    // Renderer owns this image's animated geometry.
    float camRight[3] = { 1.0f, 0.0f, 0.0f };
    float camUp[3] = { 0.0f, 1.0f, 0.0f };
    float camFwd[3] = { 0.0f, 0.0f, -1.0f };
    float camNear = 0.1f;
    float camFar = 10000.0f;
    float camFovY = 0.6f;             // vertical FOV in radians
    bool camIsOrtho = false;
    bool fgFillBgOnMiss = false;      // bake Maya viewport background into miss pixels for clean FG silhouettes
    bool fgBgGradient = false;
    float fgBgTop[3] = { 0.36f, 0.36f, 0.36f };
    float fgBgBot[3] = { 0.10f, 0.10f, 0.10f };
    // Physical Thin-Lens Camera Depth of Field (Arnold persp_camera & Maya Camera DOF)
    float dofFocusDist = 5.0f;        // world-space focus plane distance along camFwd
    float dofApertureRadius = 0.0f;   // world-space thin-lens aperture radius (0 = pinhole / disabled)
    uint32_t dofBlades = 0;           // 0..2 = circular, 3..40 = N-sided polygon
    float dofRotationRad = 0.0f;      // aperture blade rotation in radians
    float dofCurvature = 0.0f;        // blade curvature (-20..20, 0 = straight)
    float dofAspectRatio = 1.0f;      // anamorphic aspect ratio (> 0, default 1.0)
    // Unified DX12 aiToon / Lambert / surfaceShader lighting parameters (100% matching ai_toon_surface.ogsfx)
    uint32_t toonLightCount = 0;
    uint32_t toonEnergyConserving = 1;
    float toonShadowDensity = 1.0f;
    uint32_t toonCastShadows = 0;
    float toonLightDirFlags[4][4] = {};
    float toonLightColorLum[4][4] = {};
    // Double-buffered ping-pong DX12 <-> OpenGL Zero-Copy slot selection for decoupled background async worker
    bool playbackPingPong = false; // Protect the last submitted color/depth/fog set.
    bool asyncZeroCopyPingPong = false;
    uint64_t asyncHoldColorGen = 0ull;
    uint64_t asyncHoldDepthGen = 0ull;
    uint64_t asyncHoldVolGen = 0ull;
};

struct RtxGpuInfo {
    std::string name;
    uint32_t vendorId = 0;            // 0x10DE=NVIDIA, 0x1002=AMD, 0x8086=Intel
    uint32_t deviceId = 0;
    int rtxSeries = 0;                // 0=non-RTX/unknown, 20, 30, 40, 50, ...
    int dlssFgHwMaxMult = 1;          // 1=unsupported, 2=RTX 40 (2x), 6=RTX 50+ (up to 6x)
};

struct RtxSharedTexExport {
    void* ntHandle = nullptr;         // Win32 HANDLE from ID3D12Device::CreateSharedHandle (owned by RtxEngine)
    uint64_t allocBytes = 0;          // Exact SizeInBytes from GetResourceAllocationInfo
    uint32_t width = 0;
    uint32_t height = 0;
    uint64_t generation = 0;          // Unique non-zero ID per allocated resource
};

static constexpr uint32_t kRtxFgMaxGenFrames = 5u; // up to 6x (5 AI frames + 1 real frame)

struct RtxInteropFrame {
    bool presentPrevious = false;
    bool valid = false;
    bool hasVolFog = false;
    RtxSharedTexExport color;         // DXGI_FORMAT_R16G16B16A16_FLOAT
    RtxSharedTexExport depth;         // DXGI_FORMAT_R32_FLOAT
    RtxSharedTexExport volFog;        // DXGI_FORMAT_R16G16B16A16_FLOAT (valid if hasVolFog)
    uint32_t fgGenCount = 0;          // >0 when Direct RTX DLSS-FG generated Zero-Copy G1..GK
    RtxSharedTexExport fgGen[kRtxFgMaxGenFrames]; // DXGI_FORMAT_R16G16B16A16_FLOAT
    void* fenceNtHandle = nullptr;    // Shared DX12->GL ID3D12Fence Win32 HANDLE (signaled only by DX12)
    uint64_t fenceGen = 0;
    void* glToDxFenceNtHandle = nullptr; // Shared GL->DX12 ID3D12Fence Win32 HANDLE (signaled only by OpenGL)
    uint64_t glToDxFenceGen = 0;
    uint64_t dx12DoneFenceVal = 0;    // OpenGL waits for dxToGlFence >= dx12DoneFenceVal before sampling
    float depthJitterX = 0.0f;        // Sub-texel jitter offset baked into depth buffer when sampleIdx==0
    float depthJitterY = 0.0f;
};

struct RtxFgExtInteropTargets {
    bool valid = false;
    RtxSharedTexExport extColor;      // DXGI_FORMAT_R16G16B16A16_FLOAT (GL writes composited viewport color)
    RtxSharedTexExport extDepth;      // DXGI_FORMAT_R32_FLOAT (GL writes composited [0..1] depth)
    RtxSharedTexExport genOut[kRtxFgMaxGenFrames]; // DXGI_FORMAT_R16G16B16A16_FLOAT (DX12 writes G1..GK)
    uint32_t genOutCount = 0;
    void* fenceNtHandle = nullptr;
    uint64_t fenceGen = 0;
    void* glToDxFenceNtHandle = nullptr;
    uint64_t glToDxFenceGen = 0;
};

struct RtxCompileProgress {
    bool active = false;
    uint32_t done = 0;
    uint32_t total = 0;
    uint32_t threads = 0;
    std::string currentShader;
};

class RtxEngine {
public:
    RtxEngine();
    ~RtxEngine();

    bool initialize(const std::string& shaderDir);
    void shutdown();
    bool isAvailable() const;
    bool hasVolumeMesh() const;
    const std::string& lastError() const;
    RtxCompileProgress shaderCompileProgress() const;

    // GPU model detection & RTX series classification
    const RtxGpuInfo& gpuInfo() const;
    static RtxGpuInfo probeGpuInfo();
    static RtxGpuInfo classifyNvidiaGpu(const std::string& name, uint32_t vendorId, uint32_t deviceId);

    // Returns OIDN device type: 0=unavailable, 1=CPU, 2=SYCL, 3=CUDA, 4=HIP
    int oidnDeviceType() const;
    const std::string& oidnStatusString() const;
    // Lightweight filesystem check (no DLL load) for UI status before RTX initializes
    static bool probeOidnInstalled(const std::string& hintDir = "");

    // NVIDIA DLSS 4.5+ (Super Resolution K/L/M & Ray Reconstruction RR2) status
    int upscalerStatus(uint32_t provider) const;
    const std::string& altUpscalerInfo() const;
    bool isDlssAvailable() const;
    bool isDlssRrAvailable() const;
    const std::string& dlssStatusString() const;
    static bool probeDlssInstalled(const std::string& hintDir = "");
    static bool probeDlssRrInstalled(const std::string& hintDir = "");

    // NVIDIA DLSS Frame Generation (DLSS-G / Multi Frame Generation) status & outputs
    bool isDlssFgAvailable() const;
    bool isFsrFgAvailable() const;
    int dlssFgMaxMultiplier() const;
    const std::string& dlssFgStatusString() const;
    const std::string& dlssFgLastDiag() const;
    static bool probeDlssFgInstalled(const std::string& hintDir = "");
    uint32_t generatedFrameCount() const;
    const uint16_t* getGeneratedFrame(uint32_t idx, uint32_t& outW, uint32_t& outH) const;

    bool uploadScene(const RtxSceneUpload& scene);
    // Sub-millisecond material/texture-only GPU update (zero mesh extraction, zero BLAS/TLAS rebuild!)
    bool updateMaterials(const std::vector<RtxMaterial>& materials, const std::vector<RtxTextureUpload>& textures);
    // Ultra-fast (~1-3ms) incremental overlay BLAS + optional base triMat patch + TLAS update
    // for mesh add/remove/re-assign without rebuilding the large base static BLAS!
    bool updateOverlay(
        const RtxGeometryGroup& ovBoth,
        const RtxGeometryGroup& ovShadowOnly,
        const RtxGeometryGroup& ovPrimaryOnly,
        const std::vector<RtxMaterial>& materials,
        const std::vector<RtxTextureUpload>& textures,
        const std::vector<RtxTriMatPatch>& triMatPatches,
        const std::vector<RtxInstanceDesc>& liveInstances,
        bool isolatedOnly = false
    );
    // Ultra-fast (~1-4ms) incremental Dynamic BLAS rebuild + optional Static NaN-retirement refit + Overlay + TLAS update
    // Handles static->dynamic promotion, topology edits (extrude/bevel/delete/edge-loop), and mesh add/remove
    // WITHOUT touching or rebuilding the large Base Static BLAS from scratch!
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
    );
    // Ultra-fast (<0.3ms CPU + fused GPU Refit inside renderFrame!) dynamic vertex update for deforming/moving meshes!
    // dynVerts must match the exact concatenated vertex layout of (dynGroupBoth, dynGroupShadowOnly, dynGroupPrimaryOnly).
    // When dirtyCount > 0, only [dirtyStart .. dirtyStart+dirtyCount) is copied to GPU!
    // When uvOnly == true, skips BLAS refit & TLAS rebuild completely (zero BVH cost for UV editing!).
    bool updateDynamicVertices(const RtxVertex* dynVerts, uint32_t dynVertCount, uint32_t dirtyStart = 0u, uint32_t dirtyCount = 0u, bool uvOnly = false);
    // Direct L1-hot parallel worker staging: returns mapped GPU UPLOAD staging pointer (seeded on first use)
    // so worker threads can scatter dirty 4K-vert chunks straight into staging with zero extra main-thread memcpy!
    bool preparePlaybackCache(uint32_t count);
    bool updatePlaybackVertices(const RtxVertex* vertices, uint32_t count, uint64_t signature, uint32_t dirtyStart, uint32_t dirtyCount);
    void releasePlaybackCache();
    std::string playbackCacheStats() const;
    RtxVertex* beginDynamicStaging(const RtxVertex* seedVerts, uint32_t expectedCount);
    bool commitDynamicStaging(uint32_t expectedCount, uint32_t dirtyStart, uint32_t dirtyCount, bool uvOnly = false);
    RtxVertex* beginOverlayStaging(const RtxVertex* seedVerts, uint32_t expectedCount);
    bool commitOverlayStaging(uint32_t expectedCount, uint32_t dirtyStart, uint32_t dirtyCount, bool uvOnly = false);
    bool updateOverlayVertices(const RtxVertex* ovVerts, uint32_t ovVertCount, uint32_t dirtyStart = 0u, uint32_t dirtyCount = 0u, bool uvOnly = false);
    // Zero-BLAS-refit in-place static VB range update (e.g. UV editing on a static mesh without promoting or retiring it!)
    bool updateStaticVerticesRange(uint32_t firstVert, const RtxVertex* verts, uint32_t vertCount);
    uint32_t dynamicVertexCount() const;
    uint32_t overlayVertexCount() const;
    // Ultra-fast (~0.1ms) TLAS-only update when proxies move or MASH instancers animate (zero BLAS rebuild!)
    bool updateInstances(const std::vector<RtxInstanceDesc>& newInstances);
    // Set immediately before staging TLAS instances. The original primary
    // and shadow masks are retained independently of this membership set.
    void setAbsentStaticObjects(const std::vector<uint32_t>& ids);
    // A synchronous object-mode click, using only the current, completed TLAS.
    // A nonnegative instance index refers to the CPU-side live instance list.
    bool pickSurface(const float ray[24], uint32_t& packedMaterial, int& instance);
    bool uploadSkyEnv(int width, int height, const float* rgba32f);
    void uploadLightLinkMasks(const uint32_t* masks, uint32_t objCount);
    void uploadLightBlockers(const RtxLightBlocker* blockers, uint32_t count);
    void uploadProjLayers(const RtxWorldProjLayer* layers, uint32_t count);
    void uploadToonData(const RtxToonData* data, uint32_t count);
    void uploadMeshLightTris(const RtxMeshLightTri* tris, uint32_t count);
    void uploadUdimTables(const RtxUdimSet* sets, uint32_t setCount, const int32_t* tileMap, uint32_t tileMapCount);
    void uploadOslData(
        const RtxOslInstr* instrs, uint32_t instrCount,
        const float* consts4, uint32_t constCount,
        const float* params4, uint32_t paramCount,
        const RtxOslProbe* probes, uint32_t probeCount,
        const RtxOslStage* stages, uint32_t stageCount,
        const RtxOslBinding* bindings, uint32_t bindingCount
    );
    void uploadObjectTransforms(const float* invWorld3x4, const float* toWorld3x4, uint32_t objCount);
    void setOslJitDxil(const uint8_t* dxil, size_t dxilSize, uint64_t jitKey);
    void resetAccumulation();
    void resetSamplesOnly();
    void resetFrameGen();
    // Runs NVIDIA DLSS Frame Generation / Multi Frame Generation on an external full-viewport
    // RGBA16F color + R32F OpenGL [0..1] depth buffer (enables FG for aiToon & hybrid RTX+aiToon scenes!).
    bool evaluateExternalFrameGen(
        const uint16_t* rgba16f,
        const float* glDepth32f,
        uint32_t width,
        uint32_t height,
        const RtxFrameParams& params,
        bool forceReset
    );
    // Zero-Copy GPU-only Full-Viewport DLSS-FG (zero glReadPixels, zero CPU memcpy, zero waitGpu stalls!)
    bool prepareExternalFrameGenInterop(uint32_t width, uint32_t height, RtxFgExtInteropTargets& outTargets);
    bool evaluateExternalFrameGenZeroCopy(
        uint32_t width,
        uint32_t height,
        const RtxFrameParams& params,
        bool forceReset,
        uint64_t glReadyFenceVal,
        uint64_t& outDxDoneFenceVal,
        uint32_t& outGenCount
    );
    uint32_t sampleCount() const;
    // Live Viewer Post-Composite Zero-Copy DLSS-FG: runs DLSS-G on the final composited
    // bottom-up Linear HDR texture (with volFog, pencil lines, DOF, bloom, grade already applied)
    // using the current frame's exact DXR per-object motion vectors and Reversed-Z depth.
    bool evaluateViewerCompositedFrameGen(
        void* compositedHdrTexD3d12,
        uint32_t width,
        uint32_t height,
        const RtxFrameParams& params,
        uint32_t requestedMult,
        bool forceReset,
        RtxInteropFrame& outFrame
    );

    // Zero-Copy DX12 <-> OpenGL hardware fence handshake helpers
    bool isZeroCopyInteropSupported() const;
    uint64_t reserveInteropFenceValue();
    void markInteropGlSignaled(uint64_t val, uint64_t colorGen = 0ull, uint64_t depthGen = 0ull, uint64_t volGen = 0ull);
    void* viewerQueue();

    bool viewerGeometry(uint64_t* addresses) const;
    bool bindViewerVertexPages(void* commandList, uint32_t rootSlot) const;
    uint32_t uploadedVertexCount() const;
    void waitInteropDx12Done();

    // Renders frame and outputs either Zero-Copy DX12 shared handles (when outInterop != nullptr and supported)
    // or host-readable RGBA16F (outColorW x outColorH) + R32F depth (outDepthW x outDepthH).
    // When DLSS is active, traces at optimal render resolution and upscales on GPU to full (displayW x displayH)!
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
        const uint16_t** outVolFogRgba16f = nullptr,
        uint32_t* outVolW = nullptr,
        uint32_t* outVolH = nullptr,
        RtxInteropFrame* outInterop = nullptr
    );
    void getCompDepthJitter(float& outX, float& outY) const;

private:
    struct Impl;
    Impl* m_impl = nullptr;
};

} // namespace reatoon_rtx
