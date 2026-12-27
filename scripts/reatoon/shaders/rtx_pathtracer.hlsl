// ReaPencil Hardware RTX Path Tracer (DirectX 12 DXR 1.1 / SM 6.5)
// Unbiased Arnold aiStandardSurface-matched path tracer with:
//   - Hardware RT Core RayQuery (BLAS/TLAS with separate opaque & transparent/cutout geometries)
//   - 2D CDF Importance-Sampled aiSkyDomeLight HDRI + Next-Event Estimation + MIS
//   - Unlimited analytical lights (Directional, Point, Spot, Quad Area with Arnold normalize & spread)
//   - Full multi-bounce GI, GGX VNDF specular, metallic, clearcoat, subsurface, emission, transparent glass shadows

static const float PI = 3.14159265358979323846f;
static const float INV_PI = 0.31830988618379067154f;
static const float TWO_PI = 6.28318530717958647692f;

#include "rtx_vertex_pages.hlsli"

float3 unpackOctNormal(uint packed) {
    int ix = int(packed << 16) >> 16;
    int iy = int(packed) >> 16;
    float2 e = clamp(float2(float(ix), float(iy)) * (1.0f / 32767.0f), float2(-1.0f, -1.0f), float2(1.0f, 1.0f));
    float3 v = float3(e.x, e.y, 1.0f - abs(e.x) - abs(e.y));
    if (v.z < 0.0f) {
        float2 s = float2(v.x >= 0.0f ? 1.0f : -1.0f, v.y >= 0.0f ? 1.0f : -1.0f);
        v.xy = (1.0f - abs(v.yx)) * s;
    }
    return normalize(v);
}

float2 unpackHalf2(uint packed) {
    return float2(f16tof32(packed & 0xFFFFu), f16tof32(packed >> 16u));
}

struct RtxMaterial {
    float3 baseColor;
    float baseWeight;
    float3 specColor;
    float specWeight;
    float specRoughness;
    float specIOR;
    float metalness;
    float diffRoughness;
    float3 coatColor;
    float coatWeight;
    float coatRoughness;
    float coatIOR;
    float sssWeight;
    float transmission;
    float3 sssColor;
    float opacity;
    float3 emissionColor;
    float emissionWeight;
    int baseTexIdx;
    int pbrTexIdx;
    int opacityTexIdx;
    int normalTexIdx;
    int emissionTexIdx;
    uint flags;        // bit0=alphaCutout, bit1=arnoldOwned, bit2=hasNormalTex, bit3=isUnlitEmission, bit4=baseUsesUv1, bit5=detailUsesUv1, bit6=thinWalled
    float normalStrength;
    int detailTexIdx;
    uint detailBlendMode;
    float detailAlpha;
    float transExtraRough;
    float transDepth;
    float3 transColor;
    float transScatterAniso;
    float3 transScatter;
    float sssScale;
    float3 sssRadius;
    float sssAniso;
    int sssTexIdx;
    int transTexIdx;
    uint sssType;      // 0=diffusion, 1=randomwalk, 2=randomwalk_v2
    int coatTexIdx;    // optional UV coat weight map (-1 = none)
    uint projLayerStart; // start index in gProjLayers (t11)
    uint projLayerCount; // number of world-space projection / post-proj layers
    int transProjLayer;  // direct index into gProjLayers for transmission weight (-1 = none)
    float thinFilmThickness; // Arnold thinFilmThickness in nm (0 = disabled)
    float thinFilmIOR;       // Arnold thinFilmIOR (default 1.5)
    float transDispersion;   // Arnold transmissionDispersion (Abbe number Vd; 0 = disabled)
    float pad2;
    int oslBindingIdx;       // index into gOslBindings (-1 = none)
};

struct RtxWorldProjLayer {
    float4x4 worldToProjUv;
    float3 color;
    float alpha;
    int colorTexIdx;
    int projTexIdx;
    int uvMaskTexIdx;
    uint flags;        // bits 0..3: blendMode, bit4: projIsAlpha, bit5: clampOutside, bit6: invertProj,
                       // bits 8..9: targetChannel (0=baseColor, 1=coat, 2=transmission, 3=specular),
                       // bit 10: uvMaskIsAlpha
    float outsideVal;
    float3 pad;
};

struct RtxLight {
    float3 pos;
    uint type;         // 0=dir, 1=point, 2=spot, 3=quadArea, 4=meshLight
    float3 dir;        // dir: toward light; spot/quad: emit direction
    uint flags;        // bit0=emitDiff, bit1=emitSpec, bit2=normalize, bit3=castShadows, bit4=castVolShadows, bit5=lightVisible, bit6=hasTlasSurface
    float3 colorInt;   // color * intensity * 2^exposure
    float radius;      // point/spot radius, quad area, or meshLight bounding radius
    // Directional: (1 - cos(halfAngle), sin(halfAngle), 0, 0)
    float4 extra;      // spot:(cosOuter,cosInner,dropoff,0) quad:(halfW,halfH,spread,area) mesh:(asfloat(firstTri),asfloat(triCount),0,totalArea)
    float3 axisU;
    float diffScale;
    float3 axisV;
    float specScale;
    float4 decay;      // aiLightDecay: nearStart, nearEnd, farStart, farEnd
    float volumeScale; // Arnold aiVolume contribution multiplier (default 1.0)
    float indirectScale; // Arnold aiIndirect contribution multiplier for bounce > 0 (default 1.0)
    int goboTexIdx;    // bindless gTextures[] index for Arnold aiGobo slidemap or textured color (-1 = none)
    float goboDensity; // Arnold aiGobo density (0 = full slidemap, 1 = black)
    uint blockerMaskLo;
    uint blockerMaskHi;
    float shadowDensity;
    uint quadShapePacked; // low16=aiRoundness (UNORM16), high16=aiSoftEdge (UNORM16)
};

struct RtxMeshLightTri {
    float3 p0;
    float cdf;
    float3 p1;
    float area;
    float3 p2;
    uint lightIdx;
    uint uv0;
    uint uv1;
    uint uv2;
    uint pad;
};

struct RtxLightBlocker {
    float4x4 worldToLocal;
    uint geomType;     // 0=box, 1=sphere, 2=plane, 3=cylinder
    float density;     // >0 blocks inside/hit; <0 inverted (blocks outside/miss)
    float ramp;
    float roundness;
    float widthEdge;
    float heightEdge;
    uint rampAxis;     // 0=X, 1=Y, 2=Z
    uint pad;
};

struct RtxToonData {
    int toonMode;
    int shadowInvert;
    int highlightSource;
    int opacitySource;
    int projTarget;
    int clampOutput;
    int isTransparent;
    int shadowTexIdx;
    int baseRampTexIdx;
    int specRampTexIdx;
    int shadowFacingTexIdx;
    int highlightFacingTexIdx;
    int highlightTexIdx;
    int projTexIdx;
    float shadowMix;
    float indirectDiffuse;
    float3 shadowColor;
    float specAnisotropy;
    float specRotation;
    float highlightMix;
    float rimWeight;
    float rimWidth;
    float3 rimColor;
    float rimTint;
    float4x4 projMatrix;
};

static const int kUdimTexIdBase = 2048;
static const uint kMaxUdimSets = 512u;
static const uint kMaxUdimTileEntries = 8192u;

struct RtxUdimSet {
    int minU;
    int minV;
    int cols;
    int rows;
    uint tableOffset;
    int fallbackTexIdx;
    uint flags;
    uint pad;
};

cbuffer FrameCB : register(b0) {
    float4x4 gInvViewProj;
    float4x4 gViewProj;
    float4x4 gSkyInvRot;
    float3 gCamPos;
    uint gWidth;
    float3 gSkyColorTint;
    uint gHeight;
    uint gSampleIndex;
    uint gSppThisFrame;
    uint gMaxBounces;
    uint gLightCount;
    uint gSkyWidth;
    uint gSkyHeight;
    float gSkyIntensity;
    float gSkyTotalFlux;
    float gSkyDiffScale;
    float gSkySpecScale;
    uint gSkyCameraVis;
    uint gOnlyArnoldPrimary;
    float gIndirectClamp;
    uint gMaxDiffDepth;
    uint gMaxSpecDepth;
    uint gUseDlss;
    float4x4 gPrevViewProj;
    float2 gJitterOffset;
    uint gMaxTransDepth;
    uint gMaxVolumeDepth;
    // Real-time Atmospheric Volumetric Fog (aiAtmosphereVolume / aiFog / ReaPencil Override)
    uint gVolFogMode;          // 0=Off, 1=AtmosphereVolume, 2=HeightFog (aiFog)
    float gVolFogDensity;      // scattering density (or aiFog distance)
    float gVolFogAniso;        // Henyey-Greenstein eccentricity (-0.95..0.95)
    float gVolFogAtten;        // Beer-Lambert extinction/attenuation
    float3 gVolFogColor;       // scattering rgbDensity (or aiFog color)
    float gVolFogMaxDist;      // max trace distance for sky rays
    float3 gVolFogAttenColor;  // extinction rgbAttenuation
    float gVolFogHeight;       // aiFog height falloff
    float3 gVolFogGroundPt;    // aiFog ground point
    float gVolFogAffectCam;    // aiAtmosphereVolume affectCamera (0..1)
    float3 gVolFogGroundN;     // aiFog ground normal (unit)
    uint gVolFogSamples;       // volumetric samples per light per frame
    float gSkyVolumeScale;     // aiSkyDomeLight.aiVolume
    uint gLightLinkObjCount;   // 0=off; >0=per-obj 256-bit light link mask count
    uint gLightBlockerCount;   // number of active aiLightBlocker entries (0..64)
    uint gSceneFlags;          // bit0=hasNonOpaqueOrTrans, bit1=inInteraction
    // Physical Thin-Lens Camera Depth of Field (Arnold persp_camera & Maya Camera DOF)
    float3 gCamRight;          // unit world right vector
    float gDofApertureRadius;  // world-space thin-lens radius (0 = pinhole / disabled)
    float3 gCamUp;             // unit world up vector
    float gDofFocusDist;       // world-space focus plane distance along gCamFwd
    float3 gCamFwd;            // unit world forward vector
    uint gDofBlades;           // 0..2 = circular, 3..40 = N-sided polygon
    float gDofRotation;        // aperture blade rotation in radians
    float gDofCurvature;       // blade curvature (-20..20, 0 = straight)
    float gDofAspectRatio;     // anamorphic aspect ratio (>0, default 1.0)
    float gCamNear;            // camera near clip plane distance
    // Unified DX12 aiToon / Lambert / surfaceShader lighting parameters
    uint gToonLightCount;
    uint gToonEnergyConserving;
    float gToonShadowDensity;
    uint gToonCastShadows;
    float4 gToonLightDirFlags[4];
    float4 gToonLightColorLum[4];
    // Spatiotemporal seed & exact per-vertex / per-instance previous-frame motion vectors
    uint gTemporalSeed;
    uint gDynVertStart;
    uint gOverlayVertStart;
    uint gPrevInstCount;
    // Exact FP64-derived Reversed-Z (1=near, 0=far) projection coefficients + camera-relative ray origin
    // Prevents FP32 ray-unprojection 10x10 block quantization & FP16 depth collapse on Maya default persp (near=0.1)!
    float4 gRevDepthViewCol2;   // xyz = viewMtx col 2, w = zEyeBias at gCamPos
    float4 gRevDepthProjCoeffs; // x = revProj[2][2], y = revProj[3][2], z = revProj[2][3], w = revProj[3][3]
    uint gHasRevDepthCoeffs;
    float3 gCamRayOrigin;       // Exact world origin added after camera-relative gInvViewProj unprojection
};

RaytracingAccelerationStructure gScene : register(t0);
StructuredBuffer<uint> gIndices : register(t2);
StructuredBuffer<uint> gTriMat : register(t3);
StructuredBuffer<RtxMaterial> gMaterials : register(t4);
StructuredBuffer<RtxLight> gLights : register(t5);
Texture2D<float4> gSkyEnv : register(t6);
StructuredBuffer<float> gSkyMarginalCDF : register(t7);
StructuredBuffer<float> gSkyConditionalCDF : register(t8);
StructuredBuffer<uint> gLightLinkMasks : register(t9);
StructuredBuffer<RtxLightBlocker> gLightBlockers : register(t10);
StructuredBuffer<RtxWorldProjLayer> gProjLayers : register(t11);
StructuredBuffer<uint> gInstanceFirstTri : register(t12);
StructuredBuffer<RtxToonData> gToonData : register(t13);
StructuredBuffer<RtxMeshLightTri> gMeshLightTris : register(t14);
StructuredBuffer<RtxUdimSet> gUdimSets : register(t15);
StructuredBuffer<int> gUdimTileMap : register(t16);
StructuredBuffer<RtxVertex> gPrevDynVertices : register(t17);
StructuredBuffer<float3x4> gPrevInstanceWorld : register(t18);
Texture2D<float4> gOslBaseLit : register(t19);
Texture2D<float4> gOslNormRough : register(t20);
Texture2D<float4> gOslEmitMetal : register(t21);

// Unified OSL / Graph VM buffers (t27..t34, bound via rLightLink[1] for per-candidate-hit opacity cutout!)
struct RtxOslInstr { uint opDst; uint a; uint b; uint c; };
struct RtxOslProbe {
    uint type; uint flags; uint samples; uint targetParamSlot;
    float4 param0; float4 param1; float4 colorWhite; float4 colorBlack;
};
struct RtxOslStage {
    uint instrStart; uint instrCount; uint constStart; uint paramStart;
    uint probeStart; uint probeCount; uint mode; uint flags;
    uint outRegs0; uint outRegs1; uint busInPacked0; uint busInPacked1;
    float4 overlayColor; float4 overlayPbr;
};
struct RtxOslBinding { uint stageStart; uint stageCount; uint flags; uint pad; };
struct RtxOslMat3x4 { float4 r0; float4 r1; float4 r2; };

StructuredBuffer<RtxOslInstr> gOslInstrs : register(t27);
StructuredBuffer<float4> gOslConsts : register(t28);
StructuredBuffer<float4> gOslParams : register(t29);
StructuredBuffer<RtxOslProbe> gOslProbes : register(t30);
StructuredBuffer<RtxOslStage> gOslStages : register(t31);
StructuredBuffer<RtxOslBinding> gOslBindings : register(t32);
StructuredBuffer<RtxOslMat3x4> gOslObjInvWorld : register(t33);
StructuredBuffer<RtxOslMat3x4> gOslObjToWorld : register(t34);

bool isLightLinked(uint objId, uint lightIdx) {
    if (gLightLinkObjCount == 0u || objId >= gLightLinkObjCount) return true;
    uint wordIdx = objId * 8u + (lightIdx >> 5u);
    return ((gLightLinkMasks[wordIdx] & (1u << (lightIdx & 31u))) != 0u);
}

float evalSingleLightBlocker(RtxLightBlocker blk, float3 pos, float3 lightPos) {
    float factor = 0.0f;
    float we = max(blk.widthEdge, 0.0f);
    float he = max(blk.heightEdge, 0.0f);

    if (blk.geomType == 2u) {
        // Plane: strict ray-quad intersection against local XY square [-0.5, 0.5]^2 at z=0
        // (widthEdge/heightEdge expand outward to 0.5+we / 0.5+he, matching Arnold light_blocker!)
        float3 p0 = mul(blk.worldToLocal, float4(pos, 1.0f)).xyz;
        float3 p1 = mul(blk.worldToLocal, float4(lightPos, 1.0f)).xyz;
        float dz = p1.z - p0.z;
        if (abs(dz) > 1e-6f) {
            float t = -p0.z / dz;
            if (t > 1e-4f && t < 1.0f - 1e-4f) {
                float ix = lerp(p0.x, p1.x, t);
                float iy = lerp(p0.y, p1.y, t);
                float halfX = 0.5f + we;
                float halfY = 0.5f + he;
                float ax = abs(ix);
                float ay = abs(iy);
                if (ax <= halfX + 1e-4f && ay <= halfY + 1e-4f) {
                    float fx = (we > 1e-4f) ? smoothstep(halfX, 0.5f, ax) : 1.0f;
                    float fy = (he > 1e-4f) ? smoothstep(halfY, 0.5f, ay) : 1.0f;
                    factor = fx * fy;
                    if (abs(blk.ramp) > 1e-4f) {
                        float uRamp = saturate((blk.rampAxis == 1u) ? (iy + 0.5f) : (ix + 0.5f));
                        factor *= (blk.ramp > 0.0f) ? saturate(uRamp / blk.ramp) : saturate((1.0f - uRamp) / (-blk.ramp));
                    }
                }
            }
        }
    } else {
        // Volumetric region blockers (0=box, 1=sphere, 3=cylinder): evaluate shading point pos in local space
        // widthEdge / heightEdge expand outward past [-0.5, 0.5] exactly as in Arnold light_blocker!
        float3 p = mul(blk.worldToLocal, float4(pos, 1.0f)).xyz;
        if (blk.geomType == 0u) {
            float halfX = 0.5f + we;
            float halfY = 0.5f + he;
            float halfZ = 0.5f + we;
            float ax = abs(p.x);
            float ay = abs(p.y);
            float az = abs(p.z);
            if (ax <= halfX + 1e-4f && ay <= halfY + 1e-4f && az <= halfZ + 1e-4f) {
                float fx = (we > 1e-4f) ? (smoothstep(halfX, 0.5f, ax) * smoothstep(halfZ, 0.5f, az)) : 1.0f;
                float fy = (he > 1e-4f) ? smoothstep(halfY, 0.5f, ay) : 1.0f;
                factor = fx * fy;
                if (abs(blk.ramp) > 1e-4f) {
                    float cAxis = saturate((blk.rampAxis == 0u) ? (p.x + 0.5f) : ((blk.rampAxis == 1u) ? (p.y + 0.5f) : (p.z + 0.5f)));
                    factor *= (blk.ramp > 0.0f) ? saturate(cAxis / blk.ramp) : saturate((1.0f - cAxis) / (-blk.ramp));
                }
            }
        } else if (blk.geomType == 1u) {
            float r = length(p);
            float halfR = 0.5f + we;
            if (r <= halfR + 1e-4f) {
                factor = (we > 1e-4f) ? smoothstep(halfR, 0.5f, r) : 1.0f;
            }
        } else {
            float r = length(p.xz);
            float ay = abs(p.y);
            float halfR = 0.5f + we;
            float halfY = 0.5f + he;
            if (r <= halfR + 1e-4f && ay <= halfY + 1e-4f) {
                float fx = (we > 1e-4f) ? smoothstep(halfR, 0.5f, r) : 1.0f;
                float fy = (he > 1e-4f) ? smoothstep(halfY, 0.5f, ay) : 1.0f;
                factor = fx * fy;
            }
        }
    }

    float d = blk.density;
    if (d >= 0.0f) {
        return saturate(1.0f - d * factor);
    } else {
        // Negative density in Arnold inverts the blocker: allows light ONLY inside/through the blocker!
        return saturate(1.0f - (-d) * (1.0f - factor));
    }
}

float evalLightBlockers(RtxLight lt, float3 pos, float3 lightPos) {
    if (gLightBlockerCount == 0u || (lt.blockerMaskLo == 0u && lt.blockerMaskHi == 0u)) return 1.0f;
    float atten = 1.0f;
    uint n = min(gLightBlockerCount, 64u);
    uint mLo = lt.blockerMaskLo;
    [loop]
    while (mLo != 0u) {
        uint b = firstbitlow(mLo);
        mLo &= (mLo - 1u);
        if (b >= n) break;
        atten *= evalSingleLightBlocker(gLightBlockers[b], pos, lightPos);
        if (atten <= 1e-5f) return 0.0f;
    }
    uint mHi = lt.blockerMaskHi;
    [loop]
    while (mHi != 0u) {
        uint b = firstbitlow(mHi) + 32u;
        mHi &= (mHi - 1u);
        if (b >= n) break;
        atten *= evalSingleLightBlocker(gLightBlockers[b], pos, lightPos);
        if (atten <= 1e-5f) return 0.0f;
    }
    return atten;
}

// Bindless material textures (unbounded descriptor table in space1)
Texture2D<float4> gTextures[] : register(t0, space1);
SamplerState gLinearWrap : register(s0);
SamplerState gLinearClamp : register(s1);

RWTexture2D<float4> gAccumColor : register(u0);
RWTexture2D<float4> gAlbedoOut : register(u1);
RWTexture2D<float4> gNormalDepthOut : register(u2);
RWTexture2D<float> gNdcDepthOut : register(u3);
RWTexture2D<float4> gAccumSpec : register(u4);
RWTexture2D<float2> gMotionVecOut : register(u5);
RWTexture2D<float4> gRrDiffAlbedoOut : register(u6);
RWTexture2D<float4> gRrSpecAlbedoOut : register(u7);
RWTexture2D<float4> gRrNormRoughOut : register(u8);
RWTexture2D<float> gRrSpecHitDistOut : register(u9);
RWTexture2D<float4> gAccumVolFog : register(u10);
RWTexture2D<float> gCompDepthOut : register(u11);

// --- Fast PCG Hash RNG ---
uint pcgHash(uint v) {
    uint state = v * 747796405u + 2891336453u;
    uint word = ((state >> ((state >> 28u) + 4u)) ^ state) * 277803737u;
    return (word >> 22u) ^ word;
}

float rand01(inout uint rng) {
    rng = pcgHash(rng);
    return (float)(rng & 0x00FFFFFFu) * (1.0f / 16777216.0f);
}

float2 rand2(inout uint rng) {
    return float2(rand01(rng), rand01(rng));
}

// --- Spatiotemporal Blue Noise (4x4 Tile-Hashed Bayer Multi-Jitter + Golden-Ratio/R2 Sequence) ---
// Optimal 2x2 & 4x4 local blue-noise stratification with per-tile PCG flip/transpose + Cranley-Patterson
// shift to eliminate macro-scale diagonal lattice striping (e.g. IGN ~14.9px diagonal hatching in bright beams).
static const uint kBayer4[16] = {
     0u,  8u,  2u, 10u,
    12u,  4u, 14u,  6u,
     3u, 11u,  1u,  9u,
    15u,  7u, 13u,  5u
};

uint bayer4TileIdx(uint2 px, uint tileHash) {
    uint lx = px.x & 3u;
    uint ly = px.y & 3u;
    if ((tileHash & 1u) != 0u) lx ^= 3u;
    if ((tileHash & 2u) != 0u) ly ^= 3u;
    if ((tileHash & 4u) != 0u) {
        uint tmp = lx; lx = ly; ly = tmp;
    }
    return kBayer4[(ly << 2u) | lx];
}

float ignBlue1D(uint2 px, uint seq, uint dim) {
    uint2 tile = px >> 2u;
    uint h = pcgHash((tile.x * 73856093u) ^ (tile.y * 19349663u) ^ ((dim + 1u) * 83492791u));
    uint idx = bayer4TileIdx(px, h);
    float cp = float((h >> 8u) & 0xFFFFu) * (1.0f / 65536.0f);
    float base = (float(idx) + 0.5f) * (1.0f / 16.0f) + cp;
    return frac(base + 0.6180339887f * float(seq + 1u));
}

float2 ignBlue2D(uint2 px, uint seq, uint dim) {
    uint2 tile = px >> 2u;
    uint h0 = pcgHash((tile.x * 73856093u) ^ (tile.y * 19349663u) ^ ((dim * 2u + 1u) * 83492791u));
    uint h1 = pcgHash(h0 ^ 0x9E3779B9u);
    uint uIdx = bayer4TileIdx(px, h0);
    // Orthogonal 4x4 multi-jittered companion index: every 2x2 block spans all 4 quarters in BOTH u & v,
    // and all 16 (u_hi, v_hi) cells in [0,1)^2 are hit exactly once per 4x4 tile!
    uint uHi = uIdx >> 2u;
    uint uLo = uIdx & 3u;
    uint vIdx = ((uHi ^ uLo) << 2u) | (uHi ^ 2u);
    float2 cp = float2(
        float((h0 >> 8u) & 0xFFFFu),
        float((h1 >> 8u) & 0xFFFFu)
    ) * (1.0f / 65536.0f);
    float2 base = (float2(float(uIdx), float(vIdx)) + 0.5f) * (1.0f / 16.0f) + cp;
    return frac(base + float(seq + 1u) * float2(0.7548776662f, 0.5698402910f));
}

// Reversed-Z [1=near, 0=far] hardware NDC depth for DLSS / DLSS-RR / Direct RTX DLSS-FG.
// Uses FP64-derived eye-space projection coefficients to avoid FP32 cancellation even at far=1e9.
float computeReversedNdcDepth(float3 worldPos, float4 clipP) {
    if (gHasRevDepthCoeffs != 0u) {
        float zEye = dot(worldPos - gCamPos, gRevDepthViewCol2.xyz) + gRevDepthViewCol2.w;
        float zClipRev = zEye * gRevDepthProjCoeffs.x + gRevDepthProjCoeffs.y;
        float wClip    = zEye * gRevDepthProjCoeffs.z + gRevDepthProjCoeffs.w;
        return saturate(zClipRev / max(wClip, 1e-6f));
    }
    return saturate((clipP.w - clipP.z) / max(2.0f * clipP.w, 1e-6f));
}

float luminance(float3 c) {
    return dot(c, float3(0.2126f, 0.7152f, 0.0722f));
}

float misWeight(float pdfA, float pdfB) {
    float a2 = pdfA * pdfA;
    float b2 = pdfB * pdfB;
    return a2 / max(a2 + b2, 1e-12f);
}

void buildOrthonormalBasis(float3 N, out float3 T, out float3 B) {
    float s = (N.z >= 0.0f) ? 1.0f : -1.0f;
    float a = -1.0f / (s + N.z);
    float b = N.x * N.y * a;
    T = float3(1.0f + s * N.x * N.x * a, s * b, -s * N.x);
    B = float3(b, s + N.y * N.y * a, -N.y);
}

// Uniform solid angle over an Arnold distant light. With normalization on,
// the sampling PDF cancels the radiance normalization. For a delta light
// preserve both the original direction and the random sequence.
float3 sampleDistantLight(RtxLight lt, float2 primaryXi, bool useQmc, inout uint rng) {
    float3 axis = normalize(lt.dir);
    if (lt.extra.x <= 0.0f) return axis;
    float2 xi = useQmc ? primaryXi : rand2(rng);
    float oneMinusCos = xi.x * lt.extra.x;
    float sinTheta = sqrt(oneMinusCos * (2.0f - oneMinusCos));
    float phi = TWO_PI * xi.y;
    float3 T, B;
    buildOrthonormalBasis(axis, T, B);
    return axis * (1.0f - oneMinusCos) + sinTheta * (cos(phi) * T + sin(phi) * B);
}

// --- Exact Arnold skydome_light latlong mapping (verified via kick.exe) ---
// -Z -> u=0/1, +X -> u=0.25, +Z -> u=0.50, -X -> u=0.75; +Y -> v=0 (top), -Y -> v=1 (bottom)
float2 dirToSkyUV(float3 dWorld) {
    float3 d = normalize(mul((float3x3)gSkyInvRot, dWorld));
    float u = frac(0.5f - atan2(d.x, d.z) * (1.0f / TWO_PI));
    float v = acos(clamp(d.y, -1.0f, 1.0f)) * INV_PI;
    return float2(u, clamp(v, 1e-4f, 1.0f - 1e-4f));
}

float3 skyUVToDirWorld(float2 uv, out float sinTheta) {
    float theta = clamp(uv.y, 1e-4f, 1.0f - 1e-4f) * PI;
    sinTheta = max(sin(theta), 1e-5f);
    float phi = (0.5f - uv.x) * TWO_PI;
    float3 dLocal = float3(sinTheta * sin(phi), cos(theta), sinTheta * cos(phi));
    // Transpose of orthonormal gSkyInvRot is local-to-world
    float3x3 rotL2W = transpose((float3x3)gSkyInvRot);
    return normalize(mul(rotL2W, dLocal));
}

float3 evalSkyRadiance(float3 dWorld, out float skyPdf) {
    skyPdf = 0.0f;
    if (gSkyIntensity <= 0.0f || gSkyWidth == 0u || gSkyHeight == 0u) return float3(0.0f, 0.0f, 0.0f);
    float2 uv = dirToSkyUV(dWorld);
    float3 texCol = gSkyEnv.SampleLevel(gLinearWrap, uv, 0).rgb;
    float lum = max(luminance(texCol), 1e-5f);
    if (gSkyTotalFlux > 1e-6f) {
        // gSkyTotalFlux already sums (lum * sinTheta), so sinTheta cancels with dOmega = (2*PI^2*sinTheta)/(W*H)
        skyPdf = (lum / gSkyTotalFlux) * (float(gSkyWidth) * float(gSkyHeight)) / (2.0f * PI * PI);
    }
    return texCol * gSkyColorTint * gSkyIntensity;
}

uint binarySearchCDF(StructuredBuffer<float> buf, uint offset, uint count, float u) {
    uint lo = 0u;
    uint hi = count - 1u;
    while (lo < hi) {
        uint mid = (lo + hi) >> 1u;
        if (buf[offset + mid] < u) lo = mid + 1u;
        else hi = mid;
    }
    return lo;
}

float3 sampleSkyDirection(float2 xi, out float3 skyRad, out float skyPdf) {
    uint y = binarySearchCDF(gSkyMarginalCDF, 0u, gSkyHeight, xi.y);
    uint rowOff = y * gSkyWidth;
    uint x = binarySearchCDF(gSkyConditionalCDF, rowOff, gSkyWidth, xi.x);
    // Exact continuous inverse-CDF sub-texel interpolation within texel (x, y):
    // eliminates discrete pinpoint-light shadow facets from low-res / solid-color SkyDome maps!
    float yPrev = (y > 0u) ? gSkyMarginalCDF[y - 1u] : 0.0f;
    float yCurr = gSkyMarginalCDF[y];
    float subY = saturate((xi.y - yPrev) / max(yCurr - yPrev, 1e-7f));
    float xPrev = (x > 0u) ? gSkyConditionalCDF[rowOff + x - 1u] : 0.0f;
    float xCurr = gSkyConditionalCDF[rowOff + x];
    float subX = saturate((xi.x - xPrev) / max(xCurr - xPrev, 1e-7f));
    float2 uv = float2((float(x) + subX) / float(gSkyWidth), (float(y) + subY) / float(gSkyHeight));
    float sinTheta;
    float3 dWorld = skyUVToDirWorld(uv, sinTheta);
    float3 texCol = gSkyEnv.Load(int3(x, y, 0)).rgb;
    float lum = max(luminance(texCol), 1e-5f);
    skyPdf = (lum / max(gSkyTotalFlux, 1e-6f)) * (float(gSkyWidth) * float(gSkyHeight)) / (2.0f * PI * PI);
    skyRad = texCol * gSkyColorTint * gSkyIntensity;
    return dWorld;
}

// --- Material Texture Sampling (supports both standard bindless IDs < 2048 and virtual UDIM sets >= 2048) ---
int lookupUdimTile(RtxUdimSet u, int du, int dv) {
    if (du < 0 || du >= u.cols || dv < 0 || dv >= u.rows) return -1;
    uint mapIdx = u.tableOffset + (uint)(dv * u.cols + du);
    if (mapIdx >= kMaxUdimTileEntries) return -1;
    return gUdimTileMap[mapIdx];
}

float4 sampleMatTex(int texIdx, float2 uv) {
    if (texIdx < 0) return float4(1.0f, 1.0f, 1.0f, 1.0f);
    if (texIdx >= kUdimTexIdBase) {
        uint udimIdx = (uint)(texIdx - kUdimTexIdBase);
        if (udimIdx >= kMaxUdimSets) return float4(1.0f, 1.0f, 1.0f, 1.0f);
        RtxUdimSet u = gUdimSets[udimIdx];
        if (u.cols <= 0 || u.rows <= 0) {
            int fb = u.fallbackTexIdx;
            if (fb >= 0 && fb < kUdimTexIdBase) {
                return gTextures[NonUniformResourceIndex(fb)].SampleLevel(gLinearClamp, saturate(uv), 0);
            }
            return float4(1.0f, 1.0f, 1.0f, 1.0f);
        }
        int tileU = (int)floor(uv.x);
        int tileV = (int)floor(uv.y);
        float2 localUv = uv - float2((float)tileU, (float)tileV);
        int du = tileU - u.minU;
        int dv = tileV - u.minV;
        int resolvedTex = lookupUdimTile(u, du, dv);
        // Handle barycentric precision jitter across integer tile boundaries (both upper and lower edges)
        if (resolvedTex < 0) {
            int stepU = (localUv.x < 1e-4f) ? -1 : ((localUv.x > 1.0f - 1e-4f) ? 1 : 0);
            int stepV = (localUv.y < 1e-4f) ? -1 : ((localUv.y > 1.0f - 1e-4f) ? 1 : 0);
            if (stepU != 0) {
                int cand = lookupUdimTile(u, du + stepU, dv);
                if (cand >= 0) {
                    resolvedTex = cand;
                    localUv.x = (stepU < 0) ? 1.0f : 0.0f;
                }
            }
            if (resolvedTex < 0 && stepV != 0) {
                int cand = lookupUdimTile(u, du, dv + stepV);
                if (cand >= 0) {
                    resolvedTex = cand;
                    localUv.y = (stepV < 0) ? 1.0f : 0.0f;
                }
            }
            if (resolvedTex < 0 && stepU != 0 && stepV != 0) {
                int cand = lookupUdimTile(u, du + stepU, dv + stepV);
                if (cand >= 0) {
                    resolvedTex = cand;
                    localUv = float2((stepU < 0) ? 1.0f : 0.0f, (stepV < 0) ? 1.0f : 0.0f);
                }
            }
        }
        if (resolvedTex >= 0 && resolvedTex < kUdimTexIdBase) {
            return gTextures[NonUniformResourceIndex(resolvedTex)].SampleLevel(gLinearClamp, localUv, 0);
        }
        if (u.fallbackTexIdx >= 0 && u.fallbackTexIdx < kUdimTexIdBase) {
            return gTextures[NonUniformResourceIndex(u.fallbackTexIdx)].SampleLevel(gLinearClamp, saturate(localUv), 0);
        }
        return float4(1.0f, 1.0f, 1.0f, 1.0f);
    }
    return gTextures[NonUniformResourceIndex(texIdx)].SampleLevel(gLinearWrap, uv, 0);
}

float4 projParamVec(float4x4 m, uint idx) {
    // Unpacks floats [idx*4 .. idx*4+3] from column-major float4x4 (matches Python mat16[idx*4 : idx*4+4])
    return float4(m[0][idx], m[1][idx], m[2][idx], m[3][idx]);
}

float4 sampleLut1D(int texIdx, float u) {
    float s = saturate(u);
    if (texIdx < 0) return float4(s, s, s, s);
    float su = clamp(s, 0.5f / 512.0f, 1.0f - 0.5f / 512.0f);
    return sampleMatTex(texIdx, float2(su, 0.5f));
}

// --- 3D Procedural Noise (aiNoise FBM & aiCellNoise Worley) ---
float hash31(int3 p) {
    uint h = (uint)p.x * 374761393u + (uint)p.y * 668265263u + (uint)p.z * 2147483647u;
    h = (h ^ (h >> 13u)) * 1274126177u;
    return float((h ^ (h >> 16u)) & 0x00FFFFFFu) / 16777215.0f;
}

float3 hash33(int3 p) {
    uint h0 = (uint)p.x * 374761393u + (uint)p.y * 668265263u + (uint)p.z * 1442695041u;
    uint h1 = h0 ^ 0x27d4eb2du;
    uint h2 = h0 ^ 0x165667b1u;
    h0 = ((h0 ^ (h0 >> 13u)) * 1274126177u); h0 ^= (h0 >> 16u);
    h1 = ((h1 ^ (h1 >> 13u)) * 1274126177u); h1 ^= (h1 >> 16u);
    h2 = ((h2 ^ (h2 >> 13u)) * 1274126177u); h2 ^= (h2 >> 16u);
    return float3(h0 & 0xFFFFu, h1 & 0xFFFFu, h2 & 0xFFFFu) / 65535.0f;
}

float valueNoise3D(float3 p) {
    int3 i = (int3)floor(p);
    float3 f = frac(p);
    f = f * f * (3.0f - 2.0f * f);
    float c000 = hash31(i + int3(0, 0, 0));
    float c100 = hash31(i + int3(1, 0, 0));
    float c010 = hash31(i + int3(0, 1, 0));
    float c110 = hash31(i + int3(1, 1, 0));
    float c001 = hash31(i + int3(0, 0, 1));
    float c101 = hash31(i + int3(1, 0, 1));
    float c011 = hash31(i + int3(0, 1, 1));
    float c111 = hash31(i + int3(1, 1, 1));
    float c00 = lerp(c000, c100, f.x);
    float c10 = lerp(c010, c110, f.x);
    float c01 = lerp(c001, c101, f.x);
    float c11 = lerp(c011, c111, f.x);
    return lerp(lerp(c00, c10, f.y), lerp(c01, c11, f.y), f.z);
}

float evalNoise3D(float3 p, int octaves, float lacunarity, float distortion, float amplitude) {
    if (abs(distortion) > 1e-4f) {
        float3 d = float3(
            valueNoise3D(p + float3(17.1f, 3.7f, 9.2f)),
            valueNoise3D(p + float3(5.3f, 23.9f, 11.4f)),
            valueNoise3D(p + float3(13.7f, 7.1f, 31.3f))
        ) * 2.0f - 1.0f;
        p += d * distortion;
    }
    float acc = 0.0f;
    float norm = 0.0f;
    float amp = 1.0f;
    float freq = 1.0f;
    int nOct = clamp(octaves, 1, 8);
    [loop]
    for (int i = 0; i < nOct; ++i) {
        acc += valueNoise3D(p * freq) * amp;
        norm += amp;
        amp *= 0.5f;
        freq *= max(lacunarity, 1.0f);
    }
    return saturate((acc / max(norm, 1e-5f)) * max(amplitude, 0.0f));
}

float evalCellNoiseSingle(float3 p, float randomness, int pattern, float density) {
    int3 ip = (int3)floor(p);
    float3 fp = frac(p);
    float minD1 = 8.0f;
    float minD2 = 8.0f;
    int3 bestCell1 = ip;
    int3 bestCell2 = ip;
    float rnd = saturate(randomness);
    [loop]
    for (int dz = -1; dz <= 1; ++dz) {
        for (int dy = -1; dy <= 1; ++dy) {
            for (int dx = -1; dx <= 1; ++dx) {
                int3 cell = ip + int3(dx, dy, dz);
                float3 jitter = lerp(float3(0.5f, 0.5f, 0.5f), hash33(cell), rnd);
                float3 diff = float3(dx, dy, dz) + jitter - fp;
                float d = length(diff);
                if (d < minD1) {
                    minD2 = minD1;
                    bestCell2 = bestCell1;
                    minD1 = d;
                    bestCell1 = cell;
                } else if (d < minD2) {
                    minD2 = d;
                    bestCell2 = cell;
                }
            }
        }
    }
    // Arnold cell_noise pattern enum:
    // 0=noise1, 1=noise2, 2=cell1, 3=cell2, 4=worley1, 5=worley2, 6=alligator
    if (pattern == 2 || pattern == 0) {
        float keep = hash31(bestCell1 + int3(19, 37, 73));
        if (density < 0.9999f && keep > density) return 0.0f;
        return hash31(bestCell1);
    }
    if (pattern == 3 || pattern == 1) {
        float keep = hash31(bestCell2 + int3(19, 37, 73));
        if (density < 0.9999f && keep > density) return 0.0f;
        return hash31(bestCell2);
    }
    if (pattern == 5) {
        return saturate(minD2 - minD1);
    }
    if (pattern == 6) {
        return saturate((minD2 - minD1) * 1.25f);
    }
    return saturate(minD1);
}

float evalArnoldCellNoise3D(float3 p, int pattern, int octaves, float lacunarity, float randomness, float amplitude, float density) {
    int nOct = clamp(octaves, 1, 8);
    float acc = 0.0f;
    float norm = 0.0f;
    float amp = 1.0f;
    float freq = 1.0f;
    [loop]
    for (int i = 0; i < nOct; ++i) {
        acc += evalCellNoiseSingle(p * freq, randomness, pattern, density) * amp;
        norm += amp;
        amp *= 0.5f;
        freq *= max(lacunarity, 1.0f);
    }
    return saturate((acc / max(norm, 1e-5f)) * max(amplitude, 0.0f));
}

float evalCellNoise3D(float3 p, float randomness, float amplitude, int mode) {
    return evalArnoldCellNoise3D(p, mode, 1, 1.92f, randomness, amplitude, 1.0f);
}

// --- Real-Time Per-Pixel 2D Maya/Arnold MayaFractal (infinite resolution, Arnold-compatible fBM) ---
float gradNoise2D(float2 p) {
    int2 i = (int2)floor(p);
    float2 f = frac(p);
    float2 u = f * f * f * (f * (f * 6.0f - 15.0f) + 10.0f);
    float n00, n10, n01, n11;
    {
        uint h = (uint)i.x * 374761393u + (uint)i.y * 668265263u;
        h = (h ^ (h >> 13u)) * 1274126177u; h ^= (h >> 16u);
        float a = float(h & 0xFFFFu) * (6.2831853f / 65536.0f);
        n00 = cos(a) * f.x + sin(a) * f.y;
    }
    {
        uint h = (uint)(i.x + 1) * 374761393u + (uint)i.y * 668265263u;
        h = (h ^ (h >> 13u)) * 1274126177u; h ^= (h >> 16u);
        float a = float(h & 0xFFFFu) * (6.2831853f / 65536.0f);
        n10 = cos(a) * (f.x - 1.0f) + sin(a) * f.y;
    }
    {
        uint h = (uint)i.x * 374761393u + (uint)(i.y + 1) * 668265263u;
        h = (h ^ (h >> 13u)) * 1274126177u; h ^= (h >> 16u);
        float a = float(h & 0xFFFFu) * (6.2831853f / 65536.0f);
        n01 = cos(a) * f.x + sin(a) * (f.y - 1.0f);
    }
    {
        uint h = (uint)(i.x + 1) * 374761393u + (uint)(i.y + 1) * 668265263u;
        h = (h ^ (h >> 13u)) * 1274126177u; h ^= (h >> 16u);
        float a = float(h & 0xFFFFu) * (6.2831853f / 65536.0f);
        n11 = cos(a) * (f.x - 1.0f) + sin(a) * (f.y - 1.0f);
    }
    return lerp(lerp(n00, n10, u.x), lerp(n01, n11, u.x), u.y) * 1.41421356f;
}

float evalMayaFractal2D(float2 uv, float4 v0, float4 v1, float4 v2, float4 v3, out bool outOutside) {
    // v0: (repeatU, repeatV, offsetU, offsetV)
    // v1: (cosRot, sinRot, amplitude, ratio)
    // v2: (threshold, freqRatio, levelMin, levelMax)
    // v3: (timeVal, flagsBitmask, seedOffset, pad)
    // flagsBitmask: bit0=inflection, bit1=animated, bit2=wrapU, bit3=wrapV, bit4=mirrorU, bit5=mirrorV, bit6=stagger
    uint fbits = (uint)round(v3.y);
    bool inflection = ((fbits & 1u) != 0u);
    bool wrapU = ((fbits & 4u) != 0u);
    bool wrapV = ((fbits & 8u) != 0u);
    bool mirrorU = ((fbits & 16u) != 0u);
    bool mirrorV = ((fbits & 32u) != 0u);
    bool stagger = ((fbits & 64u) != 0u);

    float2 p = uv * v0.xy + v0.zw;
    float2 c = p - float2(0.5f, 0.5f);
    p = float2(c.x * v1.x - c.y * v1.y, c.x * v1.y + c.y * v1.x) + float2(0.5f, 0.5f);
    outOutside = ((!wrapU && (p.x < 0.0f || p.x > 1.0f)) || (!wrapV && (p.y < 0.0f || p.y > 1.0f)));
    if (outOutside) return 0.0f;

    if (stagger) {
        int row = (int)floor(p.y);
        if ((abs(row) & 1) != 0) p.x += 0.5f;
    }
    if (mirrorU) {
        int tx = (int)floor(p.x);
        float fx = frac(p.x);
        p.x = ((abs(tx) & 1) != 0) ? (1.0f - fx) : fx;
    }
    if (mirrorV) {
        int ty = (int)floor(p.y);
        float fy = frac(p.y);
        p.y = ((abs(ty) & 1) != 0) ? (1.0f - fy) : fy;
    }

    float amplitude = max(v1.z, 0.0f);
    float ratio = clamp(v1.w, 0.0f, 1.0f);
    float threshold = v2.x;
    float freqRatio = max(v2.y, 1.01f);
    float hi = max(v2.z, v2.w);
    int nOct = clamp((int)ceil(hi), 1, 14);

    float acc = 0.0f;
    float amp = 0.5f * amplitude;
    float freq = (fbits & 128u) ? max(v3.w, 0.001f) : 13.5f;
    float maxFreq = 2048.0f / max(max(abs(v0.x), abs(v0.y)), 0.05f);
    float seed = v3.z;
    float tOff = v3.x;

    [loop]
    for (int i = 0; i < nOct; ++i) {
        if (freq > maxFreq) break;
        float aa = (freq <= 0.5f * maxFreq) ? 1.0f : saturate(2.0f - freq / (0.5f * maxFreq));
        float fracW = saturate(hi - (float)i);
        float w = amp * aa * fracW;
        if (w > 1e-5f) {
            float2 octOff = float2((float)i * 17.31f + seed + tOff * 0.73f, (float)i * 31.17f - seed * 0.61f + tOff * 1.13f);
            float n = gradNoise2D(p * freq + octOff);
            acc += inflection ? (abs(n) * w * 1.85f) : (n * w);
        }
        amp *= ratio;
        freq *= freqRatio;
    }
    return inflection ? saturate(threshold + acc) : saturate(0.5f + threshold + acc);
}

// --- Hardware RT RayQuery Ambient Occlusion (aiAmbientOcclusion) ---
float evalAmbientOcclusionDXR(float3 worldPos, float3 N, float farClip, float spread, float falloff, bool invertN, inout uint rng) {
    float3 aoN = normalize(invertN ? -N : N);
    float3 T, B;
    buildOrthonormalBasis(aoN, T, B);
    float tMax = max(farClip, 1e-3f);
    float sp = clamp(spread, 0.01f, 1.0f);
    float occ = 0.0f;
    const uint kSamples = ((gSceneFlags & 4u) != 0u) ? 1u : 4u;
    [loop]
    for (uint s = 0u; s < kSamples; ++s) {
        float2 xi = rand2(rng);
        float r = sqrt(saturate((float(s) + xi.x) / float(kSamples))) * sp;
        float phi = TWO_PI * xi.y;
        float z = sqrt(max(1.0f - r * r, 0.0f));
        float3 dir = normalize(T * (r * cos(phi)) + B * (r * sin(phi)) + aoN * z);

        RayDesc ray;
        ray.Origin = worldPos + aoN * 2e-3f;
        ray.Direction = dir;
        ray.TMin = 1e-3f;
        ray.TMax = tMax;

        RayQuery<RAY_FLAG_FORCE_OPAQUE | RAY_FLAG_ACCEPT_FIRST_HIT_AND_END_SEARCH | RAY_FLAG_SKIP_CLOSEST_HIT_SHADER> q;
        q.TraceRayInline(gScene, RAY_FLAG_FORCE_OPAQUE | RAY_FLAG_ACCEPT_FIRST_HIT_AND_END_SEARCH | RAY_FLAG_SKIP_CLOSEST_HIT_SHADER, 0x02u, ray);
        q.Proceed();
        if (q.CommittedStatus() == COMMITTED_TRIANGLE_HIT) {
            float hitT = q.CommittedRayT();
            occ += (falloff > 1e-4f) ? exp(-falloff * hitT) : 1.0f;
        }
    }
    return saturate(1.0f - occ / float(kSamples));
}

// --- Hardware RT RayQuery Curvature (aiCurvature: convex / concave / both) ---
// Samples smooth interpolated hit normals within `radius` (zero flat-triangle faceting or zebra artifacts!)
// and matches Arnold's exact `bias` scaling (verified via kick.exe: bias=0->0, 0.5->1x, 1.0->~3x, no pow blow-up!).
float evalCurvatureDXR(float3 worldPos, float3 N, float radius, float bias, float mult, int mode, float threshold, inout uint rng) {
    float b = saturate(bias);
    if (b <= 1e-4f || mult <= 1e-5f) return 0.0f;
    float3 n = normalize(N);
    float3 T, B;
    buildOrthonormalBasis(n, T, B);
    float baseR = max(radius, 1e-3f);
    float sumC = 0.0f;
    const uint kProbes = ((gSceneFlags & 4u) != 0u) ? 2u : 4u;
    const float sectorAngle = TWO_PI / float(kProbes);
    [loop]
    for (uint k = 0u; k < kProbes; ++k) {
        float2 xi = rand2(rng);
        float phi = (float(k) + xi.x) * sectorAngle;
        float r = baseR * (0.25f + 0.75f * xi.y);
        float3 tangDir = T * cos(phi) + B * sin(phi);
        float3 tangOff = tangDir * r;

        // Probe 1: check for concave wall rising inside the hemisphere above the tangent offset
        float3 liftOrig = worldPos + n * (0.04f * r);
        float3 probeTop = worldPos + n * (0.65f * r) + tangOff;
        float3 toTop = probeTop - liftOrig;
        float toTopLen = length(toTop);

        RayDesc r1;
        r1.Origin = liftOrig;
        r1.Direction = toTop / max(toTopLen, 1e-5f);
        r1.TMin = 1e-4f;
        r1.TMax = toTopLen;
        RayQuery<RAY_FLAG_FORCE_OPAQUE | RAY_FLAG_SKIP_CLOSEST_HIT_SHADER> q1;
        q1.TraceRayInline(gScene, RAY_FLAG_FORCE_OPAQUE | RAY_FLAG_SKIP_CLOSEST_HIT_SHADER, 0x02u, r1);
        q1.Proceed();

        float signedCurv = 0.0f;
        if (q1.CommittedStatus() == COMMITTED_TRIANGLE_HIT) {
            uint tri1 = gInstanceFirstTri[q1.CommittedInstanceID()] + q1.CommittedPrimitiveIndex();
            float2 b1 = q1.CommittedTriangleBarycentrics();
            float b10 = 1.0f - b1.x - b1.y;
            RtxVertex v0 = readSceneVertex(gIndices[tri1 * 3u + 0u]);
            RtxVertex v1 = readSceneVertex(gIndices[tri1 * 3u + 1u]);
            RtxVertex v2 = readSceneVertex(gIndices[tri1 * 3u + 2u]);
            float3 ln1 = unpackOctNormal(v0.octNormal) * b10 + unpackOctNormal(v1.octNormal) * b1.x + unpackOctNormal(v2.octNormal) * b1.y;
            float3x4 w2o1 = q1.CommittedWorldToObject3x4();
            float3 wn1 = float3(
                w2o1[0][0] * ln1.x + w2o1[1][0] * ln1.y + w2o1[2][0] * ln1.z,
                w2o1[0][1] * ln1.x + w2o1[1][1] * ln1.y + w2o1[2][1] * ln1.z,
                w2o1[0][2] * ln1.x + w2o1[1][2] * ln1.y + w2o1[2][2] * ln1.z
            );
            float nl1 = length(wn1);
            float3 hitN1 = (nl1 > 1e-6f) ? (wn1 / nl1) : -r1.Direction;
            if (dot(hitN1, -r1.Direction) < 0.0f) hitN1 = -hitN1;
            signedCurv = -saturate(1.0f - saturate(dot(hitN1, n)));
        } else {
            // Probe 2: drop vertically along -N from probeTop and compare smooth interpolated surface normals
            RayDesc r2;
            r2.Origin = probeTop;
            r2.Direction = -n;
            r2.TMin = 1e-4f;
            r2.TMax = 1.65f * r;
            RayQuery<RAY_FLAG_FORCE_OPAQUE | RAY_FLAG_SKIP_CLOSEST_HIT_SHADER> q2;
            q2.TraceRayInline(gScene, RAY_FLAG_FORCE_OPAQUE | RAY_FLAG_SKIP_CLOSEST_HIT_SHADER, 0x02u, r2);
            q2.Proceed();
            if (q2.CommittedStatus() == COMMITTED_TRIANGLE_HIT) {
                uint tri2 = gInstanceFirstTri[q2.CommittedInstanceID()] + q2.CommittedPrimitiveIndex();
                float2 b2 = q2.CommittedTriangleBarycentrics();
                float b20 = 1.0f - b2.x - b2.y;
                RtxVertex v0 = readSceneVertex(gIndices[tri2 * 3u + 0u]);
                RtxVertex v1 = readSceneVertex(gIndices[tri2 * 3u + 1u]);
                RtxVertex v2 = readSceneVertex(gIndices[tri2 * 3u + 2u]);
                float3 ln2 = unpackOctNormal(v0.octNormal) * b20 + unpackOctNormal(v1.octNormal) * b2.x + unpackOctNormal(v2.octNormal) * b2.y;
                float3x4 w2o2 = q2.CommittedWorldToObject3x4();
                float3 wn2 = float3(
                    w2o2[0][0] * ln2.x + w2o2[1][0] * ln2.y + w2o2[2][0] * ln2.z,
                    w2o2[0][1] * ln2.x + w2o2[1][1] * ln2.y + w2o2[2][1] * ln2.z,
                    w2o2[0][2] * ln2.x + w2o2[1][2] * ln2.y + w2o2[2][2] * ln2.z
                );
                float nl2 = length(wn2);
                float3 hitN2 = (nl2 > 1e-6f) ? (wn2 / nl2) : n;
                if (dot(hitN2, n) < -0.5f) hitN2 = -hitN2;
                float turn = saturate(1.0f - saturate(dot(hitN2, n)));
                float signDir = (dot(hitN2, tangDir) >= 0.0f) ? 1.0f : -1.0f;
                signedCurv = signDir * turn;
            } else {
                signedCurv = 0.5f;
            }
        }
        float c = (mode == 1) ? max(-signedCurv, 0.0f) : ((mode == 2) ? abs(signedCurv) : max(signedCurv, 0.0f));
        sumC += c;
    }
    float biasScale = b * (0.85f + 2.15f * b);
    float val = (sumC / float(kProbes)) * biasScale;
    val = saturate((val - threshold) * max(mult, 0.0f));
    return val;
}

// --- Seamless 3D Triplanar Box Projection (aiTriplanar) ---
float4 evalTriplanarDXR(int texIdx, float3 worldPos, float3 N, float3 scale, float3 offset, float3 rotRad, float blend) {
    float3 p = worldPos * scale + offset;
    float3 an = abs(normalize(N));
    float sharpness = lerp(32.0f, 2.0f, saturate(blend));
    float3 w = pow(max(an, float3(1e-4f, 1e-4f, 1e-4f)), sharpness);
    w /= max(w.x + w.y + w.z, 1e-5f);
    float2 uvX = p.zy;
    float2 uvY = p.xz;
    float2 uvZ = p.xy;
    if (abs(rotRad.x) > 1e-4f) { float c = cos(rotRad.x), s = sin(rotRad.x); uvX = float2(c * uvX.x - s * uvX.y, s * uvX.x + c * uvX.y); }
    if (abs(rotRad.y) > 1e-4f) { float c = cos(rotRad.y), s = sin(rotRad.y); uvY = float2(c * uvY.x - s * uvY.y, s * uvY.x + c * uvY.y); }
    if (abs(rotRad.z) > 1e-4f) { float c = cos(rotRad.z), s = sin(rotRad.z); uvZ = float2(c * uvZ.x - s * uvZ.y, s * uvZ.x + c * uvZ.y); }
    float4 cx = sampleMatTex(texIdx, uvX);
    float4 cy = sampleMatTex(texIdx, uvY);
    float4 cz = sampleMatTex(texIdx, uvZ);
    return cx * w.x + cy * w.y + cz * w.z;
}

float4 evalWorldProjLayer(
    RtxWorldProjLayer pl, float3 worldPos, float3 N, bool frontFace,
    float2 baseUv, float facingRatio, inout uint rng, out float outScalar
) {
    float4 pCol = float4(1.0f, 1.0f, 1.0f, 1.0f);
    float pVal = 1.0f;
    if ((pl.flags & 262144u) != 0u) {
        // Real-time samplerInfo.pointWorld / pointObj linear coordinate LUT (dot(worldPos, v0.xyz) + v0.w)
        float4 v0 = projParamVec(pl.worldToProjUv, 0u);
        float coord = dot(worldPos, v0.xyz) + v0.w;
        pCol = sampleLut1D(pl.projTexIdx, saturate(coord));
        pVal = dot(pCol.rgb, float3(0.2126f, 0.7152f, 0.0722f));
    } else if ((pl.flags & 131072u) != 0u) {
        // Real-time aiDot(aiStateVector.N, targetDir) world-space normal directional mask
        float4 v0 = projParamVec(pl.worldToProjUv, 0u);
        float nd = dot(normalize(N), v0.xyz);
        pCol = sampleLut1D(pl.projTexIdx, saturate(nd * 0.5f + 0.5f));
        pVal = dot(pCol.rgb, float3(0.2126f, 0.7152f, 0.0722f));
    } else if ((pl.flags & 65536u) != 0u) {
        // samplerInfo.flippedNormal (0 = front face, 1 = back face)
        float fn = frontFace ? 0.0f : 1.0f;
        pCol = sampleLut1D(pl.projTexIdx, fn);
        pVal = dot(pCol.rgb, float3(0.2126f, 0.7152f, 0.0722f));
    } else if ((pl.flags & 4096u) != 0u) {
        // Real-time Hardware RT aiAmbientOcclusion
        float4 v0 = projParamVec(pl.worldToProjUv, 0u);
        float ao = evalAmbientOcclusionDXR(worldPos, N, v0.x, v0.y, v0.z, v0.w > 0.5f, rng);
        pCol = sampleLut1D(pl.projTexIdx, ao);
        pVal = dot(pCol.rgb, float3(0.2126f, 0.7152f, 0.0722f));
    } else if ((pl.flags & 8192u) != 0u) {
        // Real-time Hardware RT aiCurvature
        float4 v0 = projParamVec(pl.worldToProjUv, 0u);
        float4 v1 = projParamVec(pl.worldToProjUv, 1u);
        float curv = evalCurvatureDXR(worldPos, N, v0.x, v0.y, v0.z, (int)round(v0.w), v1.x, rng);
        pCol = sampleLut1D(pl.projTexIdx, curv);
        pVal = dot(pCol.rgb, float3(0.2126f, 0.7152f, 0.0722f));
    } else if ((pl.flags & 16384u) != 0u) {
        // Seamless 3D aiTriplanar box projection
        float4 v0 = projParamVec(pl.worldToProjUv, 0u);
        float4 v1 = projParamVec(pl.worldToProjUv, 1u);
        float4 v2 = projParamVec(pl.worldToProjUv, 2u);
        pCol = evalTriplanarDXR(pl.projTexIdx, worldPos, N, v0.xyz, v1.xyz, v2.xyz, v0.w);
        pVal = dot(pCol.rgb, float3(0.2126f, 0.7152f, 0.0722f));
    } else if ((pl.flags & 524288u) != 0u) {
        // Real-time per-pixel infinite-resolution 2D Maya/Arnold MayaFractal
        float4 v0 = projParamVec(pl.worldToProjUv, 0u);
        float4 v1 = projParamVec(pl.worldToProjUv, 1u);
        float4 v2 = projParamVec(pl.worldToProjUv, 2u);
        float4 v3 = projParamVec(pl.worldToProjUv, 3u);
        bool isOutside = false;
        float nv = evalMayaFractal2D(baseUv, v0, v1, v2, v3, isOutside);
        if (isOutside) {
            pVal = pl.outsideVal;
            pCol = float4(pVal, pVal, pVal, pVal);
        } else {
            pCol = sampleLut1D(pl.projTexIdx, nv);
            pVal = dot(pCol.rgb, float3(0.2126f, 0.7152f, 0.0722f));
        }
    } else if ((pl.flags & 32768u) != 0u) {
        // Seamless 3D aiNoise / aiCellNoise
        float4 v0 = projParamVec(pl.worldToProjUv, 0u);
        float4 v1 = projParamVec(pl.worldToProjUv, 1u);
        float4 v2 = projParamVec(pl.worldToProjUv, 2u);
        float4 v3 = projParamVec(pl.worldToProjUv, 3u);
        float3 np = (v3.y == 3 ? float3(baseUv,0) : worldPos) * v0.xyz + v1.xyz + float3(v3.x, v3.x * 0.73f, v3.x * 1.31f);
        float nv = (v2.y > 0.5f)
            ? evalArnoldCellNoise3D(np, (int)round(v2.w), (int)round(v0.w), v1.w, v2.x, v2.z, v3.z)
            : evalNoise3D(np, (int)round(v0.w), v1.w, v2.x, v2.z);
        pCol = sampleLut1D(pl.projTexIdx, nv);
        if (v2.y == 0 && v2.w == 1) {
            pCol.g = sampleLut1D(pl.projTexIdx,evalNoise3D(np+17.1,(int)v0.w,v1.w,v2.x,v2.z)).g;
            pCol.b = sampleLut1D(pl.projTexIdx,evalNoise3D(np+43.7,(int)v0.w,v1.w,v2.x,v2.z)).b;
        }
        pVal = dot(pCol.rgb, float3(0.2126f, 0.7152f, 0.0722f));
    } else if ((pl.flags & 2048u) != 0u) {
        // Real-time samplerInfo.facingRatio / aiFacingRatio
        pCol = sampleLut1D(pl.projTexIdx, saturate(facingRatio));
        pVal = dot(pCol.rgb, float3(0.2126f, 0.7152f, 0.0722f));
    } else if (pl.projTexIdx >= 0) {
        float4 q = mul(pl.worldToProjUv, float4(worldPos, 1.0f));
        bool clampOutside = ((pl.flags & 32u) != 0u);
        if (clampOutside && (q.x < 0.0f || q.x > 1.0f || q.y < 0.0f || q.y > 1.0f)) {
            pVal = pl.outsideVal;
            pCol = float4(pVal, pVal, pVal, pVal);
        } else {
            pCol = sampleMatTex(pl.projTexIdx, q.xy);
            pVal = dot(pCol.rgb, float3(0.2126f, 0.7152f, 0.0722f));
        }
    }
    if ((pl.flags & 64u) != 0u) {
        pCol.rgb = saturate(1.0f - pCol.rgb);
        pVal = saturate(1.0f - pVal);
    }
    if (pl.uvMaskTexIdx >= 0) {
        float4 ms = sampleMatTex(pl.uvMaskTexIdx, baseUv);
        float mv = ((pl.flags & 1024u) != 0u) ? ms.a : dot(ms.rgb, float3(0.2126f, 0.7152f, 0.0722f));
        pCol.rgb *= mv;
        pVal *= mv;
    }
    outScalar = saturate(pVal);
    return pCol;
}

// Arnold aiGobo projection onto SpotLight cone (dirFromLight is unit vector from light -> point)
float3 evalSpotGobo(RtxLight lt, float3 dirFromLight) {
    if (lt.goboTexIdx < 0) return float3(1.0f, 1.0f, 1.0f);
    float3 lDir = normalize(lt.dir);
    float z = dot(dirFromLight, lDir);
    if (z <= 1e-5f) return float3(0.0f, 0.0f, 0.0f);
    float cosOuter = lt.extra.x;
    float tanHalf = sqrt(max(1.0f - cosOuter * cosOuter, 1e-6f)) / max(cosOuter, 1e-4f);
    float invDen = 1.0f / max(z * tanHalf, 1e-6f);
    float u = dot(dirFromLight, lt.axisU) * invDen * 0.5f + 0.5f;
    float v = dot(dirFromLight, lt.axisV) * invDen * 0.5f + 0.5f;
    if (u < 0.0f || u > 1.0f || v < 0.0f || v > 1.0f) return float3(0.0f, 0.0f, 0.0f);
    float3 slide = sampleMatTex(lt.goboTexIdx, float2(u, v)).rgb;
    return max(slide, float3(0.0f, 0.0f, 0.0f)) * saturate(1.0f - lt.goboDensity);
}

float3 liveGraphOp(RtxWorldProjLayer pl, uint op, float4 inputColor);

void evalUvInstruction(RtxWorldProjLayer pl, uint op, float2 graphUv,
                       inout float4 live, inout float4 top, inout float4 below) {
    // Bounded postfix arithmetic. The graph compiler rejects nesting beyond two pushes.
    if (op == 14u) {
        below = top;
        top = live;
        return;
    } else if (op >= 15u && op <= 18u) {
        if (op == 15u) live = top + live;
        if (op == 16u) live = top - live;
        if (op == 17u) live = top * live;
        if (op == 18u) live = lerp(top, float4(pl.color,1), saturate(live.r));
        top = below;
    } else if (op == 19u) {
        live.gb = pl.color.gb;
    } else if (op == 8u) {
        live = pl.colorTexIdx >= 0 ? sampleMatTex(pl.colorTexIdx, graphUv) : float4(pl.color, 1);
    } else {
        if (op == 13u) {
            // Arnold U/V modes use unwrapped surface UVs, even with Input connected.
            float mode = projParamVec(pl.worldToProjUv, 0u).w;
            if (mode == 1) live.r = graphUv.x;
            if (mode == 2) live.r = graphUv.y;
        }
        live = float4(liveGraphOp(pl,op,op == 10u ? float4(graphUv,0,1) : live),1);
    }
    uint swizzle = (pl.flags >> 20u) & 7u;
    if (swizzle == 5u) live = dot(live.rgb,float3(.2126,.7152,.0722)).xxxx;
    else if (swizzle != 0u) live = live[min(swizzle-1u,3u)].xxxx;
}

// Candidate and committed hits must use the same UV program and swizzles.
float evalScalarGraph(uint start, uint end, uint target, float2 uv, uint3 ids, float2 bary) {
    float4 live = 1, top = 0, below = 0;
    [loop] for (uint i = start; i < end; ++i) {
        RtxWorldProjLayer pl = gProjLayers[i];
        float2 st = uv;
        if (pl.flags & 0x800000u)
            st = unpackHalf2(readSceneVertex(ids.x).uv1Half2)*(1-bary.x-bary.y)
               + unpackHalf2(readSceneVertex(ids.y).uv1Half2)*bary.x + unpackHalf2(readSceneVertex(ids.z).uv1Half2)*bary.y;
        evalUvInstruction(pl, pl.flags >> 24u, st, live, top, below);
        uint dst = ((pl.flags >> 8u) & 7u) | ((pl.flags >> 4u) & 8u);
        if (dst == target) return saturate(live.r);
    }
    return 1;
}

// --- Compact Unified OSL / Graph Opacity Evaluator (shared by primary, shadow, bounce, & wavefront rays!) ---
uint oslOp_HashInt3(int3 p) {
    uint h = (uint)p.x * 1619u + (uint)p.y * 31337u + (uint)p.z * 6971u + 1013904223u;
    h = (h ^ (h >> 13u)) * 1274126177u;
    return h ^ (h >> 16u);
}
float oslOp_HashFloat3(int3 p) { return (float)(oslOp_HashInt3(p) & 0x00FFFFFFu) * (1.0f / 16777216.0f); }
float3 oslOp_CellNoise3(float3 p, bool isCol) {
    int3 ip = (int3)floor(p);
    float r = oslOp_HashFloat3(ip);
    if (!isCol) return float3(r, r, r);
    return float3(r, oslOp_HashFloat3(ip + int3(17, 31, 53)), oslOp_HashFloat3(ip + int3(67, 89, 113)));
}
float oslOp_PerlinGrad(int3 g, float3 d) {
    uint h = oslOp_HashInt3(g) & 15u;
    float u = (h < 8u) ? d.x : d.y;
    float v = (h < 4u) ? d.y : ((h == 12u || h == 14u) ? d.x : d.z);
    return (((h & 1u) == 0u) ? u : -u) + (((h & 2u) == 0u) ? v : -v);
}
float oslOp_Perlin3(float3 p) {
    int3 ip = (int3)floor(p);
    float3 f = p - (float3)ip;
    float3 u = f * f * f * (f * (f * 6.0f - 15.0f) + 10.0f);
    float x00 = lerp(oslOp_PerlinGrad(ip + int3(0,0,0), f - float3(0,0,0)), oslOp_PerlinGrad(ip + int3(1,0,0), f - float3(1,0,0)), u.x);
    float x10 = lerp(oslOp_PerlinGrad(ip + int3(0,1,0), f - float3(0,1,0)), oslOp_PerlinGrad(ip + int3(1,1,0), f - float3(1,1,0)), u.x);
    float x01 = lerp(oslOp_PerlinGrad(ip + int3(0,0,1), f - float3(0,0,1)), oslOp_PerlinGrad(ip + int3(1,0,1), f - float3(1,0,1)), u.x);
    float x11 = lerp(oslOp_PerlinGrad(ip + int3(0,1,1), f - float3(0,1,1)), oslOp_PerlinGrad(ip + int3(1,1,1), f - float3(1,1,1)), u.x);
    return lerp(lerp(x00, x10, u.y), lerp(x01, x11, u.y), u.z);
}
float3 oslOp_NoiseEval(float3 p, uint dim, uint kind, bool isCol) {
    if (kind == 2u || kind == 5u) return oslOp_CellNoise3(p, isCol);
    bool uns = (kind == 1u || kind == 4u);
    float3 q = (dim <= 2u) ? float3(p.xy, 0.0f) : p;
    float v0 = oslOp_Perlin3(q);
    if (uns) v0 = 0.5f + 0.5f * v0;
    if (!isCol) return float3(v0, v0, v0);
    float v1 = oslOp_Perlin3(q + float3(31.7f, 17.3f, 11.1f));
    float v2 = oslOp_Perlin3(q + float3(63.1f, 47.9f, 29.3f));
    if (uns) { v1 = 0.5f + 0.5f * v1; v2 = 0.5f + 0.5f * v2; }
    return float3(v0, v1, v2);
}
float3 oslOp_EvalTex2DProbe(RtxOslProbe pr, float2 uv) {
    int texId = (int)pr.samples;
    if (texId < 0) return float3(1, 1, 1);
    float2 st = uv;
    if ((pr.flags & 32u) != 0u) st = st.yx;
    if ((pr.flags & 64u) != 0u) st.x = 1.0f - st.x;
    if ((pr.flags & 128u) != 0u) st.y = 1.0f - st.y;
    float rot = pr.colorWhite.w;
    if (abs(rot) > 1e-5f) {
        float2 d = st - 0.5f; float cr = cos(rot), sr = sin(rot);
        st = float2(d.x * cr - d.y * sr, d.x * sr + d.y * cr) + 0.5f;
    }
    st = st * pr.param0.xy + pr.param0.zw;
    float4 s = gTextures[NonUniformResourceIndex(texId)].SampleLevel(gLinearWrap, st, 0.0f);
    float3 val;
    if ((pr.flags & 1u) != 0u) {
        float a = ((pr.flags & 2u) != 0u) ? (1.0f - s.a) : s.a;
        val = float3(a, a, a) * pr.colorWhite.rgb + pr.colorBlack.rgb;
    } else {
        val = s.rgb * pr.colorWhite.rgb + pr.colorBlack.rgb;
        uint sw = (pr.flags >> 8u) & 7u;
        if (sw == 1u) val = val.rrr; else if (sw == 2u) val = val.ggg; else if (sw == 3u) val = val.bbb; else if (sw == 4u) val = s.aaa;
    }
    if ((pr.flags & 4u) != 0u) {
        float inMin = pr.param1.x, inMax = pr.param1.y, outMin = pr.param1.z, outMax = pr.param1.w;
        float3 t = ((pr.flags & 8u) != 0u)
            ? smoothstep(float3(inMin, inMin, inMin), float3(inMax, inMax, inMax), val)
            : saturate((val - inMin) / max(inMax - inMin, 1e-6f));
        float bias = pr.colorBlack.w;
        if (abs(bias - 0.5f) > 1e-4f) t = pow(max(t, float3(1e-6f, 1e-6f, 1e-6f)), log(clamp(bias, 0.001f, 0.999f)) / log(0.5f));
        val = lerp(float3(outMin, outMin, outMin), float3(outMax, outMax, outMax), t);
    }
    return val;
}
float3 oslOp_EvalTriplanarProbe(RtxOslProbe pr, float3 hitPos, float3 hitN, float3x4 w2o, float3x4 o2w) {
    int texId = (int)pr.samples;
    if (texId < 0) return float3(0.5f, 0.5f, 0.5f);
    uint cspace = pr.flags & 3u;
    float3 p = (cspace == 1u) ? mul(w2o, float4(hitPos, 1.0f)) : hitPos;
    float3 n = (cspace == 1u) ? normalize(mul(hitN, (float3x3)o2w)) : hitN;
    p = p * pr.param0.xyz + pr.param1.xyz;
    float3 an = abs(n);
    float maxN = max(an.x, max(an.y, an.z));
    float3 w = max(an - (maxN - max(pr.param0.w, 1e-4f)), float3(0, 0, 0));
    w /= max(w.x + w.y + w.z, 1e-6f);
    float3 accum = float3(0, 0, 0);
    bool useA = ((pr.flags & 8u) != 0u);
    if (w.x > 1e-4f) { float4 s = gTextures[NonUniformResourceIndex(texId)].SampleLevel(gLinearWrap, float2(p.z, p.y), 0.0f); accum += (useA ? s.aaa : s.rgb) * w.x; }
    if (w.y > 1e-4f) { float4 s = gTextures[NonUniformResourceIndex(texId)].SampleLevel(gLinearWrap, float2(p.x, p.z), 0.0f); accum += (useA ? s.aaa : s.rgb) * w.y; }
    if (w.z > 1e-4f) { float4 s = gTextures[NonUniformResourceIndex(texId)].SampleLevel(gLinearWrap, float2(p.x, p.y), 0.0f); accum += (useA ? s.aaa : s.rgb) * w.z; }
    return accum * pr.colorBlack.rgb;
}
float3 oslOp_ReadOp(uint idx, float3 regs[12], uint paramStart, uint constStart, uint ovCnt, uint ovSlot0, float3 ovVal0, float3 P, float3 N, float3 I, float2 uv) {
    if (idx < 96u) return (idx < 12u) ? regs[idx] : float3(0, 0, 0);
    if (idx < 192u) {
        uint slot = idx - 96u;
        if (ovCnt > 0u && slot == ovSlot0) return ovVal0;
        return gOslParams[paramStart + slot].xyz;
    }
    if (idx < 256u) {
        uint g = idx - 192u;
        if (g == 0u) return P;
        if (g == 1u || g == 2u) return N;
        if (g == 3u) return I;
        if (g == 4u) return uv.xxx;
        if (g == 5u) return uv.yyy;
        return float3(0, 0, 0);
    }
    return gOslConsts[constStart + (idx - 256u)].xyz;
}
float evalOslOpacityProbeFast(RtxOslStage stg, float3 P, float3 N, float2 uv, float3x4 o2w, float3x4 w2o) {
    if (stg.probeCount == 0u) return 1.0f;
    RtxOslProbe pr = gOslProbes[stg.probeStart];
    float3 pv = (pr.type == 2u) ? oslOp_EvalTex2DProbe(pr, uv)
              : ((pr.type == 3u) ? oslOp_EvalTriplanarProbe(pr, P, N, w2o, o2w) : float3(1, 1, 1));
    return saturate(dot(pv, float3(0.2126f, 0.7152f, 0.0722f)));
}
float evalOslOpacityStage(RtxOslStage stg, float3 P, float3 N, float3 I, float2 uv, float3x4 o2w, float3x4 w2o) {
    uint ovCnt = 0u, ovSlot0 = 0xFFFFu;
    float3 ovVal0 = float3(1, 1, 1);
    if (stg.probeCount > 0u) {
        RtxOslProbe pr = gOslProbes[stg.probeStart];
        ovSlot0 = pr.targetParamSlot;
        ovVal0 = (pr.type == 2u) ? oslOp_EvalTex2DProbe(pr, uv)
               : ((pr.type == 3u) ? oslOp_EvalTriplanarProbe(pr, P, N, w2o, o2w) : float3(1, 1, 1));
        ovCnt = 1u;
    }
    float3 regs[12];
    [unroll] for (uint ri = 0u; ri < 12u; ++ri) regs[ri] = float3(0, 0, 0);
    uint pc = 0u;
    const uint nIns = min(stg.instrCount, 96u);
    [loop]
    for (uint vmStep = 0u; vmStep < 128u && pc < nIns; ++vmStep) {
        RtxOslInstr ins = gOslInstrs[stg.instrStart + pc];
        uint op = ins.opDst & 0xFFu;
        uint dst = (ins.opDst >> 8u) & 0xFFu;
        uint sub = (ins.opDst >> 16u) & 0xFFu;
        pc++;
        if (op == 0u) continue;
        if (op == 54u) break;
        if (op == 52u) { pc = ins.a; continue; }
        float3 va = oslOp_ReadOp(ins.a, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv);
        if (op == 53u) { if (abs(va.x) < 0.5f) pc = ins.b; continue; }
        float3 res = float3(0, 0, 0);
        [branch]
        switch (op) {
            case 1u: res = (sub == 1u) ? va : va.xxx; break;
            case 2u: res = va + oslOp_ReadOp(ins.b, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv); break;
            case 3u: res = va - oslOp_ReadOp(ins.b, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv); break;
            case 4u: res = va * oslOp_ReadOp(ins.b, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv); break;
            case 5u: { float3 vb = oslOp_ReadOp(ins.b, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv); res = float3(abs(vb.x)>1e-12f?va.x/vb.x:0, abs(vb.y)>1e-12f?va.y/vb.y:0, abs(vb.z)>1e-12f?va.z/vb.z:0); break; }
            case 6u: res = -va; break;
            case 8u: { int ci = clamp((int)round(oslOp_ReadOp(ins.b, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv).x), 0, 2); float cv = (ci==0)?va.x:((ci==1)?va.y:va.z); res = float3(cv,cv,cv); break; }
            case 10u: res = float3(va.x, oslOp_ReadOp(ins.b, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv).x, oslOp_ReadOp(ins.c, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv).x); break;
            case 11u: res = abs(va); break;
            case 17u: res = pow(max(va, float3(1e-7f,1e-7f,1e-7f)), oslOp_ReadOp(ins.b, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv)); break;
            case 30u: res = min(va, oslOp_ReadOp(ins.b, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv)); break;
            case 31u: res = max(va, oslOp_ReadOp(ins.b, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv)); break;
            case 32u: res = clamp(va, oslOp_ReadOp(ins.b, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv), oslOp_ReadOp(ins.c, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv)); break;
            case 33u: res = lerp(va, oslOp_ReadOp(ins.b, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv), oslOp_ReadOp(ins.c, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv)); break;
            case 34u: res = step(va, oslOp_ReadOp(ins.b, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv)); break;
            case 35u: res = smoothstep(va, oslOp_ReadOp(ins.b, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv), oslOp_ReadOp(ins.c, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv)); break;
            case 39u: { float l = length(va - oslOp_ReadOp(ins.b, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv)); res = float3(l,l,l); break; }
            case 55u: {
                uint fsp = (sub >> 4u) & 0xFu, tsp = sub & 0xFu;
                float3 wp = (fsp == 1u) ? mul(o2w, float4(va, 1.0f)) : ((fsp == 2u) ? (gCamPos + gCamRight * va.x + gCamUp * va.y - gCamFwd * va.z) : va);
                if (tsp == 1u) res = mul(w2o, float4(wp, 1.0f));
                else if (tsp == 2u) { float3 d = wp - gCamPos; res = float3(dot(d, gCamRight), dot(d, gCamUp), -dot(d, gCamFwd)); }
                else res = wp;
                break;
            }
            case 59u: {
                uint dim = sub & 3u; bool isCol = (((sub >> 2u) & 1u) != 0u); uint kind = (sub >> 3u) & 7u;
                float3 coord = (dim == 1u) ? float3(va.x, 0, 0) : ((dim == 2u) ? float3(va.x, oslOp_ReadOp(ins.b, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv).x, 0) : va);
                res = oslOp_NoiseEval(coord, dim, kind, isCol);
                break;
            }
            case 60u: {
                int tid = (int)round(va.x);
                if (tid >= 0) {
                    float uC = oslOp_ReadOp(ins.b, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv).x;
                    float vC = oslOp_ReadOp(ins.c, regs, stg.paramStart, stg.constStart, ovCnt, ovSlot0, ovVal0, P, N, I, uv).x;
                    float4 s = gTextures[NonUniformResourceIndex(tid)].SampleLevel(gLinearWrap, float2(uC, (sub >= 2u) ? vC : (1.0f - vC)), 0.0f);
                    res = ((sub & 1u) != 0u) ? s.aaa : s.rgb;
                }
                break;
            }
            default: break;
        }
        if (dst < 12u) regs[dst] = res;
    }
    uint rOut = stg.outRegs1 & 0xFFu;
    if (rOut >= 12u) return 1.0f;
    float3 ov3 = regs[rOut];
    return saturate(((stg.flags & 2u) != 0u) ? dot(ov3, float3(0.2126f, 0.7152f, 0.0722f)) : ov3.x);
}

float evalHitOpacity(uint triIdx, uint overrideMatPlus1, float2 bary, float3 rayDir, float3x4 o2w, float3x4 w2o, bool fullOslVm) {
    uint matId = (overrideMatPlus1 > 0u) ? (overrideMatPlus1 - 1u) : (gTriMat[triIdx] & 0xFFFFu);
    RtxMaterial m = gMaterials[matId];
    float op = m.opacity;
    if (m.opacityTexIdx >= 0) {
        uint i0 = gIndices[triIdx * 3u + 0u];
        uint i1 = gIndices[triIdx * 3u + 1u];
        uint i2 = gIndices[triIdx * 3u + 2u];
        float b0 = 1.0f - bary.x - bary.y;
        float2 uv = readSceneVertex(i0).uv * b0 + readSceneVertex(i1).uv * bary.x + readSceneVertex(i2).uv * bary.y;
        if ((m.opacityTexIdx & 0x20000000) != 0 && m.oslBindingIdx >= 0) {
            RtxOslBinding cBind = gOslBindings[m.oslBindingIdx];
            if ((cBind.flags & 2u) != 0u && cBind.pad < cBind.stageCount) {
                float3 p0 = mul(o2w, float4(readSceneVertex(i0).pos, 1.0f));
                float3 p1 = mul(o2w, float4(readSceneVertex(i1).pos, 1.0f));
                float3 p2 = mul(o2w, float4(readSceneVertex(i2).pos, 1.0f));
                float3 hitP = p0 * b0 + p1 * bary.x + p2 * bary.y;
                float3 gN = cross(p1 - p0, p2 - p0);
                float gLen = length(gN);
                float3 hitN = (gLen > 1e-10f) ? (gN / gLen) : float3(0, 1, 0);
                RtxOslStage stg = gOslStages[cBind.stageStart + cBind.pad];
                op *= fullOslVm
                    ? evalOslOpacityStage(stg, hitP, hitN, rayDir, uv, o2w, w2o)
                    : evalOslOpacityProbeFast(stg, hitP, hitN, uv, o2w, w2o);
            }
        } else if (m.opacityTexIdx & 0x40000000) {
            op *= evalScalarGraph(m.projLayerStart + (m.opacityTexIdx & 0x3fffffff), m.projLayerStart + m.projLayerCount,
                                  13u, uv, uint3(i0,i1,i2), bary);
        } else {
            op *= saturate(sampleMatTex(m.opacityTexIdx, uv).r);
        }
    }
    return saturate(op);
}

float3 evalVolumeMeshSigT(RtxMaterial vm) {
    float d = max(vm.baseWeight, 0.0f);
    float3 tColV = clamp(vm.transColor, float3(1e-4f, 1e-4f, 1e-4f), float3(1.0f, 1.0f, 1.0f));
    float3 sigT = (-log(tColV) / max(vm.transDepth, 1e-4f)) * d;
    float3 sigS = max(vm.baseColor * vm.specWeight, float3(0, 0, 0)) * d;
    return max(sigT, sigS);
}

// --- Shadow Ray with Colored Transmissive Attenuation, Glass & Alpha Cutout ---
float3 traceShadowTransmittanceRGB(float3 origin, float3 dir, float tMax, bool startInVol = false, uint startVolMatId = 0u) {
    float remT = max(tMax - 2e-3f, 2e-3f);
    const bool effStartVol = startInVol && ((startVolMatId & 0x80000000u) != 0u);
    const bool opaqueOnly = ((gSceneFlags & 1u) == 0u) && ((gSceneFlags & 8u) == 0u) && !effStartVol;
    if (opaqueOnly) {
        RayDesc ray;
        ray.Origin = origin;
        ray.Direction = dir;
        ray.TMin = 1e-3f;
        ray.TMax = remT;
        RayQuery<RAY_FLAG_FORCE_OPAQUE | RAY_FLAG_ACCEPT_FIRST_HIT_AND_END_SEARCH | RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> q;
        q.TraceRayInline(gScene, RAY_FLAG_NONE, 0x02u, ray);
        q.Proceed();
        return (q.CommittedStatus() == COMMITTED_TRIANGLE_HIT) ? float3(0.0f, 0.0f, 0.0f) : float3(1.0f, 1.0f, 1.0f);
    }

    float3 transmittance = float3(1.0f, 1.0f, 1.0f);
    float3 curOrig = origin;
    const uint maxSteps = ((gSceneFlags & 2u) != 0u) ? 4u : 8u;
    bool inShdVol = effStartVol;
    float shdVolEntryT = 0.0f;
    float shdTraveled = 0.0f;
    float3 shdVolSigT = effStartVol ? evalVolumeMeshSigT(gMaterials[startVolMatId & 0xFFFFu]) : float3(0.0f, 0.0f, 0.0f);

    [loop]
    for (uint step = 0u; step < maxSteps; ++step) {
        if (remT <= 2e-3f) break;
        RayDesc ray;
        ray.Origin = curOrig;
        ray.Direction = dir;
        ray.TMin = 1e-3f;
        ray.TMax = remT;

        RayQuery<RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> q;
        q.TraceRayInline(gScene, RAY_FLAG_NONE, 0x02u, ray);

        while (q.Proceed()) {
            if (q.CandidateType() == CANDIDATE_NON_OPAQUE_TRIANGLE) {
                uint triIdx = gInstanceFirstTri[q.CandidateInstanceID()] + q.CandidatePrimitiveIndex();
                float op = evalHitOpacity(triIdx, q.CandidateInstanceContributionToHitGroupIndex(), q.CandidateTriangleBarycentrics(), dir, q.CandidateObjectToWorld3x4(), q.CandidateWorldToObject3x4(), false);
                if (op >= 0.995f) {
                    q.CommitNonOpaqueTriangleHit();
                    return float3(0.0f, 0.0f, 0.0f);
                } else if (op > 0.005f) {
                    transmittance *= (1.0f - op);
                    if (max(transmittance.r, max(transmittance.g, transmittance.b)) < 0.005f) {
                        q.Abort();
                        return float3(0.0f, 0.0f, 0.0f);
                    }
                }
            }
        }

        if (q.CommittedStatus() != COMMITTED_TRIANGLE_HIT) {
            if (inShdVol) {
                float seg = max(shdTraveled + remT - shdVolEntryT, 0.0f);
                float maxSeg = (tMax < 1e7f) ? 500000.0f : 200000.0f;
                transmittance *= exp(-shdVolSigT * min(seg, maxSeg));
            }
            return transmittance;
        }

        // Check if committed opaque hit is an aiStandardVolume mesh (bit 7 = 128u) or transmissive dielectric
        uint triIdx = gInstanceFirstTri[q.CommittedInstanceID()] + q.CommittedPrimitiveIndex();
        uint contrib = q.CommittedInstanceContributionToHitGroupIndex();
        uint matId = (contrib > 0u) ? (contrib - 1u) : (gTriMat[triIdx] & 0xFFFFu);
        RtxMaterial m = gMaterials[matId];
        float hitT = q.CommittedRayT();
        if ((m.flags & 128u) != 0u) {
            uint i0v = gIndices[triIdx * 3u + 0u];
            uint i1v = gIndices[triIdx * 3u + 1u];
            uint i2v = gIndices[triIdx * 3u + 2u];
            float3x4 o2wv = q.CommittedObjectToWorld3x4();
            float3 p0v = mul(o2wv, float4(readSceneVertex(i0v).pos, 1.0f));
            float3 p1v = mul(o2wv, float4(readSceneVertex(i1v).pos, 1.0f));
            float3 p2v = mul(o2wv, float4(readSceneVertex(i2v).pos, 1.0f));
            bool isFrontV = (dot(cross(p1v - p0v, p2v - p0v), dir) < 0.0f);
            float absHitT = shdTraveled + hitT;
            if (isFrontV) {
                if (inShdVol) {
                    float prevSeg = max(absHitT - shdVolEntryT, 0.0f);
                    transmittance *= exp(-shdVolSigT * min(prevSeg, 500000.0f));
                }
                inShdVol = true;
                shdVolEntryT = absHitT;
                shdVolSigT = evalVolumeMeshSigT(m);
            } else {
                float seg = inShdVol ? max(absHitT - shdVolEntryT, 0.0f) : absHitT;
                float d = max(m.baseWeight, 0.0f);
                if (m.transProjLayer >= 0 && d > 1e-6f) {
                    float3 midP = origin + dir * (absHitT - seg * 0.5f);
                    float pVal;
                    uint shdRngV = 0x9e3779b9u ^ triIdx ^ (gSampleIndex * 1664525u);
                    evalWorldProjLayer(gProjLayers[m.transProjLayer], midP, float3(0, 1, 0), true, float2(0.5f, 0.5f), 1.0f, shdRngV, pVal);
                    d *= saturate(pVal);
                }
                float3 tColV = clamp(m.transColor, float3(1e-4f, 1e-4f, 1e-4f), float3(1.0f, 1.0f, 1.0f));
                float3 sigT = (-log(tColV) / max(m.transDepth, 1e-4f)) * d;
                float3 sigS = max(m.baseColor * m.specWeight, float3(0, 0, 0)) * d;
                sigT = max(sigT, sigS);
                transmittance *= exp(-sigT * min(seg, 500000.0f));
                inShdVol = false;
                if (max(transmittance.r, max(transmittance.g, transmittance.b)) < 0.005f) {
                    return float3(0.0f, 0.0f, 0.0f);
                }
            }
            curOrig = curOrig + dir * (hitT + 2e-3f);
            shdTraveled += (hitT + 2e-3f);
            remT -= (hitT + 2e-3f);
            continue;
        }
        float trW = saturate(m.transmission) * (1.0f - saturate(m.metalness));
        if (trW <= 0.02f) {
            return float3(0.0f, 0.0f, 0.0f);
        }

        float f0 = (m.specIOR - 1.0f) / max(m.specIOR + 1.0f, 1e-4f);
        f0 = saturate(f0 * f0);
        // Compute exit vs entry face + UV/worldPos for textured/projected transmission shadows
        uint i0 = gIndices[triIdx * 3u + 0u];
        uint i1 = gIndices[triIdx * 3u + 1u];
        uint i2 = gIndices[triIdx * 3u + 2u];
        float3x4 o2w = q.CommittedObjectToWorld3x4();
        float3 p0 = mul(o2w, float4(readSceneVertex(i0).pos, 1.0f));
        float3 p1 = mul(o2w, float4(readSceneVertex(i1).pos, 1.0f));
        float3 p2 = mul(o2w, float4(readSceneVertex(i2).pos, 1.0f));
        float3 gN = cross(p1 - p0, p2 - p0);
        bool isFront = (dot(gN, dir) < 0.0f);
        if (m.transProjLayer >= 0) {
            float2 b = q.CommittedTriangleBarycentrics();
            float2 hitUv = readSceneVertex(i0).uv * (1.0f - b.x - b.y) + readSceneVertex(i1).uv * b.x + readSceneVertex(i2).uv * b.y;
            float3 hitPos = curOrig + dir * hitT;
            float pVal;
            float3 shdN = normalize(gN);
            float shdFr = saturate(abs(dot(shdN, dir)));
            uint shdRng = 0x9e3779b9u ^ triIdx ^ ((gTemporalSeed + gSampleIndex) * 1664525u);
            if (gProjLayers[m.transProjLayer].flags >> 24u)
                pVal = evalScalarGraph(m.transProjLayer, m.projLayerStart+m.projLayerCount, 12u, hitUv, uint3(i0,i1,i2), b);
            else
                evalWorldProjLayer(gProjLayers[m.transProjLayer], hitPos, shdN, isFront, hitUv, shdFr, shdRng, pVal);
            trW *= pVal;
        } else if (m.pbrTexIdx >= 0) {
            float2 b = q.CommittedTriangleBarycentrics();
            float2 hitUv = readSceneVertex(i0).uv * (1.0f - b.x - b.y) + readSceneVertex(i1).uv * b.x + readSceneVertex(i2).uv * b.y;
            trW *= sampleMatTex(m.pbrTexIdx, hitUv).a;
        }
        if (trW <= 0.02f) {
            return float3(0.0f, 0.0f, 0.0f);
        }

        float3 tCol = saturate(m.transColor);
        bool isThin = ((m.flags & 64u) != 0u);
        if (isThin) {
            // Thin-walled sheets have zero thickness -> ignore transDepth/transScatter volume extinction!
            float thinF = (m.thinFilmThickness > 1e-3f) ? 0.08f : f0;
            transmittance *= trW * lerp(float3(1.0f, 1.0f, 1.0f), tCol, 0.5f) * saturate(1.0f - thinF);
        } else if (!isFront) {
            // Exiting a transmissive solid or passing through the back of a single-sided sheet
            float backTr = (step == 0u) ? trW : 1.0f;
            if (m.transDepth > 1e-5f) {
                float3 sigA = -log(max(tCol, float3(1e-4f, 1e-4f, 1e-4f))) / m.transDepth;
                float3 sigS = max(m.transScatter, float3(0, 0, 0)) / m.transDepth;
                // Reduced scatter extinction accounts for forward multi-scatter illumination inside Honey/Amber
                transmittance *= backTr * exp(-(sigA + sigS * 0.40f) * hitT) * saturate(1.0f - f0);
            } else {
                transmittance *= backTr * saturate(1.0f - f0);
            }
        } else {
            // Entering a transmissive solid from outside
            if (m.transDepth > 1e-5f) {
                transmittance *= trW * saturate(1.0f - f0);
            } else {
                transmittance *= trW * lerp(float3(1.0f, 1.0f, 1.0f), tCol, 0.35f) * saturate(1.0f - f0);
            }
        }
        if (max(transmittance.r, max(transmittance.g, transmittance.b)) < 0.005f) {
            return float3(0.0f, 0.0f, 0.0f);
        }
        curOrig = curOrig + dir * (hitT + 2e-3f);
        shdTraveled += (hitT + 2e-3f);
        remT -= (hitT + 2e-3f);
    }
    return transmittance;
}

// --- Fast Bounded Mesh Boundary Hit for 3D Hardware Random-Walk SSS ---
struct SssBoundaryHit {
    bool valid;
    float t;
    float3 pos;
    float3 outGeomN;
    float3 outShadN;
};

SssBoundaryHit traceSssBoundary(float3 origin, float3 dir, float tMax, uint srcObjId) {
    SssBoundaryHit bh;
    bh.valid = false;
    bh.t = tMax;
    bh.pos = origin + dir * tMax;
    bh.outGeomN = float3(0, 1, 0);
    bh.outShadN = float3(0, 1, 0);

    RayDesc ray;
    ray.Origin = origin;
    ray.Direction = dir;
    ray.TMin = 1e-4f;
    ray.TMax = max(tMax, 2e-4f);

    RayQuery<RAY_FLAG_FORCE_NON_OPAQUE | RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> q;
    q.TraceRayInline(gScene, RAY_FLAG_FORCE_NON_OPAQUE, 0x05u, ray);
    while (q.Proceed()) {
        if (q.CandidateType() == CANDIDATE_NON_OPAQUE_TRIANGLE) {
            uint cTriIdx = gInstanceFirstTri[q.CandidateInstanceID()] + q.CandidatePrimitiveIndex();
            uint cContrib = q.CandidateInstanceContributionToHitGroupIndex();
            uint cPacked = gTriMat[cTriIdx];
            uint cMatId = (cContrib > 0u) ? (cContrib - 1u) : (cPacked & 0xFFFFu);
            if ((gMaterials[cMatId].flags & 128u) != 0u) continue;
            uint cObjId = (cContrib > 0u) ? 0u : (cPacked >> 16u);
            if (srcObjId != 0u && cObjId != srcObjId) continue;
            q.CommitNonOpaqueTriangleHit();
        }
    }

    if (q.CommittedStatus() == COMMITTED_TRIANGLE_HIT) {
        uint triIdx = gInstanceFirstTri[q.CommittedInstanceID()] + q.CommittedPrimitiveIndex();
        float2 bary = q.CommittedTriangleBarycentrics();
        float b0 = 1.0f - bary.x - bary.y;
        uint i0 = gIndices[triIdx * 3u + 0u];
        uint i1 = gIndices[triIdx * 3u + 1u];
        uint i2 = gIndices[triIdx * 3u + 2u];
        RtxVertex v0 = readSceneVertex(i0);
        RtxVertex v1 = readSceneVertex(i1);
        RtxVertex v2 = readSceneVertex(i2);
        float3x4 o2w = q.CommittedObjectToWorld3x4();
        float3x4 w2o = q.CommittedWorldToObject3x4();
        float3 p0 = mul(o2w, float4(v0.pos, 1.0f));
        float3 p1 = mul(o2w, float4(v1.pos, 1.0f));
        float3 p2 = mul(o2w, float4(v2.pos, 1.0f));
        float3 gN = cross(p1 - p0, p2 - p0);
        float gLen = length(gN);
        gN = (gLen > 1e-10f) ? (gN / gLen) : float3(0, 1, 0);
        float3 localN = unpackOctNormal(v0.octNormal) * b0 + unpackOctNormal(v1.octNormal) * bary.x + unpackOctNormal(v2.octNormal) * bary.y;
        float3 sN = float3(
            w2o[0][0] * localN.x + w2o[1][0] * localN.y + w2o[2][0] * localN.z,
            w2o[0][1] * localN.x + w2o[1][1] * localN.y + w2o[2][1] * localN.z,
            w2o[0][2] * localN.x + w2o[1][2] * localN.y + w2o[2][2] * localN.z
        );
        float sLen = length(sN);
        sN = (sLen > 1e-6f) ? (sN / sLen) : gN;
        // Outward normal: when exiting from inside, dot(outwardN, dir) >= 0!
        if (dot(gN, dir) < 0.0f) {
            gN = -gN;
            sN = -sN;
        }
        if (dot(sN, gN) < 0.0f) sN = gN;

        bh.valid = true;
        bh.t = q.CommittedRayT();
        bh.pos = p0 * b0 + p1 * bary.x + p2 * bary.y;
        bh.outGeomN = gN;
        bh.outShadN = sN;
    }
    return bh;
}

// --- Surface Hit Structure ---
struct SurfaceHit {
    float3 barycentric;
    float edgeDistance;
    // Keep the wavefront hit stride unchanged: 0 miss, 1 surface,
    // 2 secondary surface visible in reflections but not in shadow rays.
    uint valid;
    float t;
    float3 pos;
    float3 prevPos;
    float3 geomN;
    float3 shadN;
    float2 uv;
    float2 uv1;
    uint matId;
    uint objId;
    bool frontFace;
};

float3 getPrevLocalPos(uint vi, float3 curLocalPos) {
    if (vi >= gDynVertStart) {
        if (vi < gOverlayVertStart) {
            if ((gSceneFlags & 16u) != 0u) return gPrevDynVertices[vi - gDynVertStart].pos;
        } else {
            if ((gSceneFlags & 32u) != 0u) return gPrevDynVertices[vi - gDynVertStart].pos;
        }
    }
    return curLocalPos;
}

float2 computeScreenMotionVec(float4 clipP, float3 prevWorldPos) {
    float4 prevClip = mul(gPrevViewProj, float4(prevWorldPos, 1.0f));
    if (prevClip.w > 1e-4f && clipP.w > 1e-4f) {
        float2 curNdc = clipP.xy / clipP.w;
        float2 prevNdc = prevClip.xy / prevClip.w;
        return (prevNdc - curNdc) * 0.5f * float2(float(gWidth), float(gHeight));
    }
    return float2(float(gWidth) * 2.0f, float(gHeight) * 2.0f);
}

SurfaceHit traceClosest(float3 origin, float3 dir, uint mask, inout uint rng) {
    SurfaceHit hit;
    hit.valid = false;
    hit.t = 1e20f;
    hit.pos = float3(0, 0, 0);
    hit.prevPos = float3(0, 0, 0);
    hit.geomN = float3(0, 1, 0);
    hit.shadN = float3(0, 1, 0);
    hit.uv = float2(0, 0);
    hit.uv1 = float2(0, 0);
    hit.matId = 0u;
    hit.objId = 0u;
    hit.frontFace = true;

    RayDesc ray;
    ray.Origin = origin;
    ray.Direction = dir;
    ray.TMin = 1e-3f;
    ray.TMax = 1e20f;

    const bool opaqueOnly = ((gSceneFlags & 1u) == 0u);
    const uint rayFlags = opaqueOnly ? RAY_FLAG_FORCE_OPAQUE : RAY_FLAG_NONE;
    RayQuery<RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> q;
    q.TraceRayInline(gScene, rayFlags, mask, ray);

    if (opaqueOnly) {
        q.Proceed();
    } else {
        while (q.Proceed()) {
            if (q.CandidateType() == CANDIDATE_NON_OPAQUE_TRIANGLE) {
                uint cTriIdx = gInstanceFirstTri[q.CandidateInstanceID()] + q.CandidatePrimitiveIndex();
                uint cOvr = q.CandidateInstanceContributionToHitGroupIndex();
                uint cMatId = (cOvr > 0u) ? (cOvr - 1u) : (gTriMat[cTriIdx] & 0xFFFFu);
                RtxMaterial cMat = gMaterials[cMatId];
                if (mask == 0x01u && ((cMat.flags & 256u) != 0u)) {
                    // Deterministic alpha test for unified DX12 aiToon / Lambert / surfaceShader primary rays
                    // (front-to-back Over blending happens in CSMain -> zero stochastic stipple noise!)
                    RtxToonData cTd = gToonData[cMatId];
                    float op = 1.0f;
                    if (cTd.opacitySource == 1 && cMat.opacityTexIdx >= 0) {
                        float2 cb = q.CandidateTriangleBarycentrics();
                        uint ci0 = gIndices[cTriIdx * 3u + 0u];
                        uint ci1 = gIndices[cTriIdx * 3u + 1u];
                        uint ci2 = gIndices[cTriIdx * 3u + 2u];
                        float2 cuv = readSceneVertex(ci0).uv * (1.0f - cb.x - cb.y) + readSceneVertex(ci1).uv * cb.x + readSceneVertex(ci2).uv * cb.y;
                        op = saturate(sampleMatTex(cMat.opacityTexIdx, cuv).r);
                    } else if (cTd.opacitySource == 2 && cTd.projTexIdx >= 0) {
                        float3 cPos = origin + dir * q.CandidateTriangleRayT();
                        float2 cpuv = mul(cTd.projMatrix, float4(cPos, 1.0f)).xy;
                        op = saturate(sampleMatTex(cTd.projTexIdx, cpuv).a);
                    } else {
                        op = saturate(cMat.opacity);
                    }
                    if (op >= 0.004f) {
                        q.CommitNonOpaqueTriangleHit();
                    }
                } else {
                    float op = evalHitOpacity(cTriIdx, cOvr, q.CandidateTriangleBarycentrics(), dir, q.CandidateObjectToWorld3x4(), q.CandidateWorldToObject3x4(), true);
                    float opRand = (mask == 0x01u)
                        ? ((float)(pcgHash((cTriIdx * 668265263u) ^ (gSampleIndex * 26699u) ^ asuint(dir.x) ^ (asuint(dir.y) * 1973u) ^ (asuint(dir.z) * 9277u)) & 0x00FFFFFFu) * (1.0f / 16777216.0f))
                        : rand01(rng);
                    if (op >= 0.995f || (op > 0.005f && opRand < op)) {
                        q.CommitNonOpaqueTriangleHit();
                    }
                }
            }
        }
    }

    if (q.CommittedStatus() == COMMITTED_TRIANGLE_HIT) {
        uint instId = q.CommittedInstanceID();
        uint triIdx = gInstanceFirstTri[instId] + q.CommittedPrimitiveIndex();
        float2 bary = q.CommittedTriangleBarycentrics();
        float b0 = 1.0f - bary.x - bary.y;
        uint i0 = gIndices[triIdx * 3u + 0u];
        uint i1 = gIndices[triIdx * 3u + 1u];
        uint i2 = gIndices[triIdx * 3u + 2u];
        RtxVertex v0 = readSceneVertex(i0);
        RtxVertex v1 = readSceneVertex(i1);
        RtxVertex v2 = readSceneVertex(i2);

        // Hardware DXR 1.1 Instance Transform (Identity for regular meshes; full 3x4 world transform for Proxies & MASH!)
        float3x4 o2w = q.CommittedObjectToWorld3x4();
        float3x4 w2o = q.CommittedWorldToObject3x4();
        float3 p0 = mul(o2w, float4(v0.pos, 1.0f));
        float3 p1 = mul(o2w, float4(v1.pos, 1.0f));
        float3 p2 = mul(o2w, float4(v2.pos, 1.0f));

        hit.valid = 1u;
        if (mask == 0x04u && (gSceneFlags & 256u) != 0u) {
            uint slots, stride;
            gInstanceFirstTri.GetDimensions(slots, stride);
            uint instanceMask = gInstanceFirstTri[(slots >> 1u) + instId];
            if ((instanceMask & 0x02u) == 0u) hit.valid = 2u;
        }
        hit.t = q.CommittedRayT();
        hit.pos = p0 * b0 + p1 * bary.x + p2 * bary.y;
        hit.barycentric = float3(b0, bary);
        float twiceArea = length(cross(p1-p0, p2-p0));
        float3 edgeDist = hit.barycentric * twiceArea / max(float3(length(p2-p1),length(p2-p0),length(p1-p0)),1e-8);
        hit.edgeDistance = min(edgeDist.x,min(edgeDist.y,edgeDist.z));
        if (mask == 0x01u && gUseDlss != 0u) {
            float3 pv0 = getPrevLocalPos(i0, v0.pos);
            float3 pv1 = getPrevLocalPos(i1, v1.pos);
            float3 pv2 = getPrevLocalPos(i2, v2.pos);
            float3 prevLocal = pv0 * b0 + pv1 * bary.x + pv2 * bary.y;
            float3x4 prevO2w = ((gSceneFlags & 64u) != 0u && instId < gPrevInstCount)
                ? gPrevInstanceWorld[instId]
                : o2w;
            hit.prevPos = mul(prevO2w, float4(prevLocal, 1.0f));
        } else {
            hit.prevPos = hit.pos;
        }
        float3 n0 = unpackOctNormal(v0.octNormal);
        float3 n1 = unpackOctNormal(v1.octNormal);
        float3 n2 = unpackOctNormal(v2.octNormal);
        float3 localN = n0 * b0 + n1 * bary.x + n2 * bary.y;
        // Exact inverse-transpose normal transform: transpose((float3x3)w2o) * localN
        float3 interpN = float3(
            w2o[0][0] * localN.x + w2o[1][0] * localN.y + w2o[2][0] * localN.z,
            w2o[0][1] * localN.x + w2o[1][1] * localN.y + w2o[2][1] * localN.z,
            w2o[0][2] * localN.x + w2o[1][2] * localN.y + w2o[2][2] * localN.z
        );
        float3 e1 = p1 - p0;
        float3 e2 = p2 - p0;
        float3 gN = cross(e1, e2);
        float gLen = length(gN);
        hit.geomN = (gLen > 1e-10f) ? (gN / gLen) : float3(0, 1, 0);
        float nLen = length(interpN);
        hit.shadN = (nLen > 1e-6f) ? (interpN / nLen) : hit.geomN;
        hit.uv = v0.uv * b0 + v1.uv * bary.x + v2.uv * bary.y;
        hit.uv1 = unpackHalf2(v0.uv1Half2) * b0 + unpackHalf2(v1.uv1Half2) * bary.x + unpackHalf2(v2.uv1Half2) * bary.y;
        uint contrib = q.CommittedInstanceContributionToHitGroupIndex();
        uint packedTri = gTriMat[triIdx];
        hit.matId = (contrib > 0u) ? (contrib - 1u) : (packedTri & 0xFFFFu);
        hit.objId = (contrib > 0u) ? 0u : (packedTri >> 16u);
        hit.frontFace = (dot(hit.geomN, dir) < 0.0f);
        if (!hit.frontFace) {
            hit.geomN = -hit.geomN;
            hit.shadN = -hit.shadN;
        }
        // Keep shading normal in same hemisphere as geometric normal
        if (dot(hit.shadN, hit.geomN) < 0.0f) {
            hit.shadN = hit.geomN;
        }
        // Tangent-space normal map perturbation (with mirrored-UV bitangent handedness)
        RtxMaterial m = gMaterials[hit.matId];
        // Single-UV vertex fields reserve uv1.y. Carry log2(UV units/pixel)
        // with the hit without changing the shared wavefront buffer stride.
        if ((m.flags & 1024u) != 0u && abs(hit.uv1.y + 16384.f) < 1.f) {
            float4 clip = mul(gViewProj, float4(hit.pos, 1.f));
            float4 dc1 = mul(gViewProj, float4(e1, 0.f));
            float4 dc2 = mul(gViewProj, float4(e2, 0.f));
            float invW = rcp(max(abs(clip.w), 1e-6f));
            float2 ndc = clip.xy * invW;
            float2 scale = .5f * float2(gWidth, gHeight) * invW;
            float2 ds1 = (dc1.xy - ndc * dc1.w) * scale;
            float2 ds2 = (dc2.xy - ndc * dc2.w) * scale;
            float2 dt1 = v1.uv - v0.uv, dt2 = v2.uv - v0.uv;
            float texArea = abs(dt1.x * dt2.y - dt1.y * dt2.x);
            float pixelArea = abs(ds1.x * ds2.y - ds1.y * ds2.x);
            float density = .5f * log2(max(texArea / max(pixelArea, 1e-12f), 1e-15f));
            hit.uv1.y = -16384.f - clamp(density + 24.f, 0.f, 28.f);
        }
        if (m.normalTexIdx >= 0 && m.normalStrength > 1e-4f) {
            float3 mapN = sampleMatTex(m.normalTexIdx, hit.uv).xyz * 2.0f - 1.0f;
            mapN.xy *= m.normalStrength;
            // Independent displacement detail, reoriented in tangent space.
            if (m.projLayerCount > 0u) {
                RtxWorldProjLayer tail = gProjLayers[m.projLayerStart+m.projLayerCount-1u];
                if ((tail.flags >> 24u) == 27u) {
                    float3 t = normalize(float3(mapN.xy,max(mapN.z,.001)));
                    t.z += 1;
                    float3 u = sampleMatTex(tail.colorTexIdx, hit.uv).xyz*2-1;
                    u = normalize(float3(-u.xy,max(u.z,.001)));
                    mapN = normalize(t*(dot(t,u)/t.z)-u);
                }
            }
            float2 duv1 = v1.uv - v0.uv;
            float2 duv2 = v2.uv - v0.uv;
            float det = duv1.x * duv2.y - duv1.y * duv2.x;
            if (abs(det) > 1e-8f) {
                float invDet = 1.0f / det;
                float3 T = (e1 * duv2.y - e2 * duv1.y) * invDet;
                float3 B_raw = (e2 * duv1.x - e1 * duv2.x) * invDet;
                T = T - hit.shadN * dot(T, hit.shadN);
                float tLen = length(T);
                if (tLen > 1e-6f) {
                    T /= tLen;
                    float bSign = (dot(cross(hit.shadN, T), B_raw) < 0.0f) ? -1.0f : 1.0f;
                    float3 B = cross(hit.shadN, T) * bSign;
                    hit.shadN = normalize(T * mapN.x + B * mapN.y + hit.shadN * max(mapN.z, 1e-3f));
                }
            }
        }
    }
    return hit;
}

// --- Arnold Standard Surface BSDF (GGX VNDF + Metallic + Coat + Transmission/Volume + Random-Walk SSS) ---
struct EvalMat {
    float3 baseCol;
    float3 diffAlbedo;
    float3 specColor;
    float3 sssCol;
    float3 sssMfp;
    float3 transColor;
    float3 transScatter;
    float3 coatCol;
    float3 emission;
    float f0s;
    float specIOR;
    float alpha;
    float transAlpha;
    float rough;
    float coatAlpha;
    float coatWeight;
    float coatF0;
    float coatIOR;
    float metalness;
    float specWeight;
    float transmission;
    float transDepth;
    float transScatterAniso;
    float transDispersion;
    float thinFilmThickness;
    float thinFilmIOR;
    float sssWeight;
    float sssAniso;
    bool thinWalled;
    bool unlit;
    bool skipDirectShadow;
};

float3 applyMayaBlend(float3 baseCol, float3 topCol, float alpha, uint mode) {
    float a = saturate(alpha);
    if (mode == 0u) return topCol;                                                 // None
    if (mode == 4u) return baseCol + topCol * a;                                   // Add
    if (mode == 5u) return max(baseCol - topCol * a, float3(0, 0, 0));             // Subtract
    if (mode == 6u) return baseCol * (topCol * a + (1.0f - a));                    // Multiply
    if (mode == 7u) return lerp(baseCol, abs(baseCol - topCol), a);                // Difference
    if (mode == 8u) return lerp(baseCol, max(baseCol, topCol), a);                 // Lighten
    if (mode == 9u) return lerp(baseCol, min(baseCol, topCol), a);                 // Darken
    if (mode == 10u) {                                                             // Arnold layer_rgba hard_light (Maya Saturate: branches on baseCol <= 0.5!)
        float3 hl = float3(
            (baseCol.r <= 0.5f) ? (2.0f * baseCol.r * topCol.r) : (1.0f - 2.0f * (1.0f - baseCol.r) * (1.0f - topCol.r)),
            (baseCol.g <= 0.5f) ? (2.0f * baseCol.g * topCol.g) : (1.0f - 2.0f * (1.0f - baseCol.g) * (1.0f - topCol.g)),
            (baseCol.b <= 0.5f) ? (2.0f * baseCol.b * topCol.b) : (1.0f - 2.0f * (1.0f - baseCol.b) * (1.0f - topCol.b))
        );
        return lerp(baseCol, hl, a);
    }
    if (mode == 11u) return lerp(baseCol, baseCol + topCol - 2.0f * baseCol * topCol, a); // Arnold exclusion (Maya Desaturate)
    if (mode == 12u) return baseCol * (2.0f * topCol * a + (1.0f - a));            // Illuminate
    return lerp(baseCol, topCol, a);                                               // Over (1)
}

// Unary graph instructions use the upper byte of flags. Parameters share the
// projection buffer, so scalar edits never replace the input texture or UDIM.
float3 liveGraphOp(RtxWorldProjLayer pl, uint op, float4 inputColor) {
    float4 a = projParamVec(pl.worldToProjUv, 0u);
    float4 b = projParamVec(pl.worldToProjUv, 1u);
    float4 c = projParamVec(pl.worldToProjUv, 2u);
    if (op == 10u) {
        float2 q = inputColor.xy - .5;
        q = float2(q.x*b.x-q.y*b.y, q.x*b.y+q.y*b.x);
        q = (q+.5)*a.xy+a.zw-.5;
        q = float2(q.x*b.z-q.y*b.w, q.x*b.w+q.y*b.z)+.5;
        q = lerp(saturate(q),frac(q),c.yz);
        float2 d = q-.5;
        float u = c.x == 0 ? q.y : c.x == 1 ? q.x : c.x == 2 ? (q.x+q.y)*.5 :
                  c.x == 3 ? frac(atan2(d.y,d.x)/6.2831853) :
                  c.x == 5 ? 2*max(abs(d.x),abs(d.y)) : 1.41421356f*length(d);
        return sampleLut1D(pl.projTexIdx,(saturate(u)*511+.5)/512).rgb;
    }
    float3 x = inputColor.rgb;
    if (op == 13u) {
        float u = x.r + a.x*a.y;
        u = a.z == 0 ? frac(u) : a.z == 2 ? 1-abs(frac(u*.5)*2-1) : saturate(u);
        return sampleLut1D(pl.projTexIdx,(u*511+.5)/512).rgb;
    }
    if (op == 11u) return clamp(x,a.xyz,b.xyz);
    if (op == 12u) {
        if (a.w == 0) return x;
        if (a.w == 2) return x / select(abs(a.xyz) < 1e-6f, float3(1e-6f,1e-6f,1e-6f), a.xyz);
        if (a.w == 3) return pow(max(x,0),a.xyz);
        return x*a.xyz;
    }
    if (op == 1u) {
        float3 y = pow(max(x, 0.0f), a.x > 1e-4f ? rcp(a.x) : 1.0f);
        y = lerp(dot(y, float3(.2126,.7152,.0722)).xxx, y, a.y);
        y = y * exp2(a.z) * b.xyz + c.xyz;
        return max(0.0f, a.w > .5f ? 1.0f-y : y);
    }
    if (op == 2u) return saturate(1.0f-x);
    float span = max(a.y-a.x, 1e-6f);
    float3 t = saturate((x-a.x)/span);
    if (op == 3u) return lerp(a.z, a.w, t);
    if (op == 4u) {
        float hi = max(x.r,max(x.g,x.b)), lo = min(x.r,min(x.g,x.b));
        float d = max(hi-lo,1e-7f);
        float hue = hi == x.r ? (x.g-x.b)/d : (hi == x.g ? 2+(x.b-x.r)/d : 4+(x.r-x.g)/d);
        t = float3(frac(hue/6), saturate(d/max(hi,1e-7f)) * (hi>lo ? 1:0), saturate((hi-a.x)/span));
    }
    if (op == 6u || op == 7u) {
        float v = saturate((x.r-a.x)/span);
        float3 result = sampleLut1D(pl.projTexIdx, (v*511+.5)/512).rgb;
        return op == 7u ? result : lerp(a.z,a.w,result);
    }
    float3 tc = (t*511+.5)/512;
    float3 mapped = float3(sampleLut1D(pl.projTexIdx,tc.x).r,
                           sampleLut1D(pl.projTexIdx,tc.y).g,
                           sampleLut1D(pl.projTexIdx,tc.z).b);
    if (op == 4u) {
        float3 rgb = saturate(abs(frac(mapped.x + float3(0,2.0/3,1.0/3))*6-3)-1);
        return lerp(a.z,a.w,mapped.z)*lerp(1.0f.xxx,rgb,saturate(mapped.y));
    }
    return lerp(a.z,a.w,mapped);
}

// Preview shadow catcher. Share the distant light cone with surface shading.
float matteVisibility(float3 p, float3 n, uint objectId, inout uint rng) {
    float total = 0, lit = 0;
    [loop] for (uint j=0; j<gLightCount; ++j) {
        RtxLight light = gLights[j];
        if (!isLightLinked(objectId,j) || !(light.flags & 1u)) continue;
        float3 d = light.type==0 ? light.dir : light.pos-p;
        float r = max(length(d),1e-5);
        float3 L = d/r;
        if (light.type == 0u && light.extra.x > 0.0f)
            L = sampleDistantLight(light, float2(0,0), false, rng);
        float w = saturate(dot(n,L))*dot(light.colorInt,float3(.2126,.7152,.0722))*light.diffScale;
        if (light.type!=0) w /= max(r*r,1e-5);
        if (w<=0) continue;
        total += w;
        float v=1;
        if (light.flags & 8u) {
            float3 tr = traceShadowTransmittanceRGB(p+n*.002,L,light.type==0 ? 1e15 : max(r-.004,.001));
            v=lerp(1,dot(tr,float3(.2126,.7152,.0722)),saturate(light.shadowDensity));
        }
        lit += w*v;
    }
    return total>0 ? saturate(lit/total) : 1;
}

// Level 0 is a square, levels 1..log2(N) are stacked to its right.
// Filter within each subrect; wrap the bilinear taps at UV seams so the
// neighboring atlas levels never bleed into a magnified leaf.
float3 bandMipLevel(uint id, uint n, uint level, float2 st) {
    int size = int(n >> level);
    int2 offset = level == 0u ? int2(0,0) : int2(n, n - 2u * uint(size));
    float2 uv = frac(st) * float(size);
    if (all(uv >= 0.5f) && all(uv <= float(size) - 0.5f)) {
        float2 pos = (float2(offset) + uv) / float2(n+n/2u,n);
        return gTextures[NonUniformResourceIndex(id)].SampleLevel(gLinearClamp,pos,0).rgb;
    }
    float2 coord = uv - 0.5f;
    int2 p0 = int2(floor(coord));
    int2 p1 = offset + ((p0 + 1) & (size - 1));
    p0 = offset + (p0 & (size - 1));
    float2 f = frac(coord);
    float3 a = gTextures[NonUniformResourceIndex(id)].Load(int3(p0,0)).rgb;
    float3 b = gTextures[NonUniformResourceIndex(id)].Load(int3(p1.x,p0.y,0)).rgb;
    float3 c = gTextures[NonUniformResourceIndex(id)].Load(int3(p0.x,p1.y,0)).rgb;
    float3 d = gTextures[NonUniformResourceIndex(id)].Load(int3(p1,0)).rgb;
    return lerp(lerp(a,b,f.x),lerp(c,d,f.x),f.y);
}

float3 bandMipSample(uint id, float2 st, float logDensity) {
    uint width,n;
    gTextures[NonUniformResourceIndex(id)].GetDimensions(width,n);
    if (n < 4u || (n & (n-1u)) != 0u || width != n+n/2u)
        return sampleMatTex(int(id),st).rgb;
    uint last = uint(firstbithigh(n));
    float lod = clamp(logDensity + float(last),0.f,float(last));
    uint lo = uint(lod);
    float3 a = bandMipLevel(id,n,lo,st);
    if (lo == last || frac(lod) < 0.001f) return a;
    return lerp(a,bandMipLevel(id,n,lo+1u,st),frac(lod));
}

EvalMat evaluateMaterial(
    RtxMaterial m, float3 worldPos, float3 N, bool frontFace,
    float2 uv0, float2 uv1, float facingRatio, SurfaceHit surface, float3 rayDir, inout uint rng
) {
    EvalMat em;
    float2 baseUv = ((m.flags & 16u) != 0u) ? uv1 : uv0;
    float3 bCol = m.baseColor;
    if (m.baseTexIdx >= 0) {
        bCol *= sampleMatTex(m.baseTexIdx, baseUv).rgb;
    }
    if (m.detailTexIdx >= 0) {
        float2 detUv = ((m.flags & 32u) != 0u) ? uv1 : uv0;
        float4 detS = sampleMatTex(m.detailTexIdx, detUv);
        bCol = applyMayaBlend(bCol, detS.rgb, m.detailAlpha * detS.a, m.detailBlendMode);
    }
    float met = saturate(m.metalness);
    float rough = saturate(m.specRoughness);
    float sW = saturate(m.specWeight);
    float tWMap = 1.0f;
    float coatW = saturate(m.coatWeight);
    if (m.pbrTexIdx >= 0) {
        float4 pm = sampleMatTex(m.pbrTexIdx, uv0);
        met = saturate(met * pm.r);
        rough = saturate(rough * pm.g);
        sW = saturate(sW * pm.b);
        tWMap = pm.a;
    }
    if (m.coatTexIdx >= 0) {
        coatW = saturate(coatW * sampleMatTex(m.coatTexIdx, baseUv).r);
    }
    float3 graphSss = m.sssColor;
    float3 graphEmission = m.emissionColor;
    float3 graphTransmission = m.transColor;
    float3 graphSpec = m.specColor;
    float3 graphCoat = m.coatColor;
    float graphCoatRough = m.coatRoughness;
    bool graphEmits = false;
    if (m.projLayerCount > 0u) {
        float4 live = 0, top = 0, below = 0;
        const uint kDynMask = (2048u | 4096u | 8192u | 16384u | 32768u | 65536u | 131072u | 262144u | 524288u);
        [loop]
        for (uint pi = 0u; pi < m.projLayerCount; ++pi) {
            RtxWorldProjLayer pl = gProjLayers[m.projLayerStart + pi];
            uint op = pl.flags >> 24u;
            if (op == 27u) continue;
            // Arnold material modifiers follow the ordinary texture graph.
            if (op >= 20u && op <= 26u) {
                float4 a = projParamVec(pl.worldToProjUv,0u);
                float4 b = projParamVec(pl.worldToProjUv,1u);
                float3 tint = pl.color;
                if (pl.colorTexIdx>=0) tint *= sampleMatTex(pl.colorTexIdx,baseUv).rgb;
                float px = max(surface.t,1e-4)/max(float(gHeight),1);
                if (op==20u) { // car paint flakes
                    float3 coord = a.w==3 ? float3(baseUv,0) : worldPos;
                    float seed = hash31(int3(floor(coord/max(a.x,1e-6))));
                    float amount = (seed<saturate(a.y)) ? saturate(pl.alpha) : 0;
                    bCol=lerp(bCol,tint,amount);
                    rough=lerp(rough,saturate(a.z),amount);
                    met=lerp(met,1,amount);
                } else if (op==21u) { // shadow matte
                    float pdf;
                    float3 bg = a.w==0 ? evalSkyRadiance(rayDir,pdf) : a.xyz;
                    if (pl.projTexIdx>=0) bg = sampleMatTex(pl.projTexIdx,baseUv).rgb;
                    bCol=lerp(bg,tint,saturate(pl.alpha)*(1-matteVisibility(worldPos,surface.geomN,surface.objId,rng)));
                } else if (op==22u) { // wireframe
                    float width = a.w>0 ? px*b.x : b.x;
                    float wire = 1-smoothstep(width*.5,width*.5+px*.65,surface.edgeDistance);
                    bCol=lerp(a.xyz,tint,wire);
                } else if (op==23u && !frontFace) {
                    bCol=tint;
                    rough=a.x; met=a.y; sW=a.z;
                } else if (op==24u) {
                    bCol=lerp(bCol,tint,saturate(baseUv.y));
                } else if (op==25u) { // utility
                    if (a.x==1) bCol=surface.geomN*.5+.5;
                    if (a.x==2 || a.x==3) bCol=N*.5+.5;
                    if (a.x==4) bCol=surface.barycentric;
                    if (a.x==5) bCol=float3(frac(baseUv),0);
                    if (a.x==6) bCol=frac(baseUv.x).xxx;
                    if (a.x==7) bCol=frac(baseUv.y).xxx;
                    if (a.x==13 || a.x==14) bCol *= smoothstep(0,px,surface.edgeDistance);
                    if (a.y==0) bCol *= facingRatio;
                } else if (op==26u) {
                    bCol *= tint;
                }
                continue;
            }
            if (op != 0u) {
                float2 graphUv = (pl.flags & 0x800000u) ? uv1 : uv0;
                if (op == 9u) {
                    float value;
                    live = evalWorldProjLayer(pl,worldPos,N,frontFace,graphUv,facingRatio,rng,value);
                    uint swizzle = (pl.flags >> 20u) & 7u;
                    if (swizzle == 5u) live = dot(live.rgb,float3(.2126,.7152,.0722)).xxxx;
                    else if (swizzle != 0u) live = live[min(swizzle-1u,3u)].xxxx;
                } else {
                    evalUvInstruction(pl, op, graphUv, live, top, below);
                }
                uint dst = ((pl.flags >> 8u) & 7u) | ((pl.flags >> 4u) & 8u);
                if (dst == 12u) tWMap = saturate(live.r);
                if (dst == 1u) bCol = live.rgb;
                if (dst == 2u) rough = saturate(live.r);
                if (dst == 3u) met = saturate(live.r);
                if (dst == 4u) sW = saturate(live.r);
                if (dst == 5u) graphSss = live.rgb;
                if (dst == 6u) coatW = saturate(live.r);
                if (dst == 7u) { graphEmission = live.rgb; graphEmits = true; }
                if (dst == 8u) graphTransmission = live.rgb;
                if (dst == 9u) graphSpec = live.rgb;
                if (dst == 10u) graphCoat = live.rgb;
                if (dst == 11u) graphCoatRough = live.r;
                continue;
            }
            uint targetCh = (pl.flags >> 8u) & 3u;
            bool isDyn = ((pl.flags & kDynMask) != 0u);
            bool explicitUv = ((pl.flags & 0x200000u) != 0u);
            float2 colUv = explicitUv ? (((pl.flags & 0x800000u) != 0u) ? uv1 : uv0) : baseUv;
            float2 maskUv = explicitUv ? (((pl.flags & 0x400000u) != 0u) ? uv1 : uv0) : baseUv;
            float pScalar = 1.0f;
            float4 pSample = float4(1.0f, 1.0f, 1.0f, 1.0f);
            if (pl.projTexIdx >= 0 || pl.uvMaskTexIdx >= 0 || isDyn) {
                pSample = evalWorldProjLayer(pl, worldPos, N, frontFace, maskUv, facingRatio, rng, pScalar);
            }
            if (targetCh == 0u) {
                bool projIsAlpha = ((pl.flags & 16u) != 0u);
                float3 topCol = (pl.colorTexIdx >= 0) ? sampleMatTex(pl.colorTexIdx, colUv).rgb
                              : ((!projIsAlpha && (pl.projTexIdx >= 0 || isDyn)) ? (pl.color * pSample.rgb) : pl.color);
                float topAlpha = projIsAlpha ? (pl.alpha * pScalar) : pl.alpha;
                bCol = applyMayaBlend(bCol, topCol, topAlpha, pl.flags & 15u);
            } else if (targetCh == 1u) {
                coatW = saturate(coatW * pScalar);
            } else if (targetCh == 2u) {
                tWMap *= pScalar;
            } else if (targetCh == 3u) {
                sW = saturate(sW * pScalar);
            }
        }
    }
    // Sub-unity relative IOR is meaningful for Arnold reflection
    // (including total internal reflection at oblique angles).
    float ior = (m.transmission <= 1e-4f && m.specIOR > 1e-4f) ? m.specIOR : max(m.specIOR, 1.0f);
    float f0s = (ior - 1.0f) / max(ior + 1.0f, 1e-4f);
    f0s *= f0s;

    float3 bColHdr = clamp(bCol, float3(0.0f, 0.0f, 0.0f), float3(4.0f, 4.0f, 4.0f));
    float3 bColClamped = saturate(bColHdr);
    em.baseCol = bColClamped;
    em.specColor = saturate(graphSpec);
    em.f0s = f0s;
    em.specIOR = ior;
    em.metalness = met;
    em.specWeight = sW;

    // Transmission (refraction + optional Beer-Lambert volume absorption & scatter)
    em.transmission = saturate(m.transmission * tWMap) * (1.0f - met);
    float3 tCol = saturate(graphTransmission);
    if (m.transTexIdx >= 0 && em.transmission > 1e-4f) {
        tCol *= sampleMatTex(m.transTexIdx, baseUv).rgb;
    }
    em.transColor = saturate(tCol);
    em.thinWalled = ((m.flags & 64u) != 0u);
    em.transDepth = em.thinWalled ? 0.0f : max(m.transDepth, 0.0f);
    em.transScatter = em.thinWalled ? float3(0, 0, 0) : max(m.transScatter, float3(0, 0, 0));
    em.transScatterAniso = clamp(m.transScatterAniso, -0.95f, 0.95f);
    em.transDispersion = em.thinWalled ? 0.0f : max(m.transDispersion, 0.0f);
    em.thinFilmThickness = max(m.thinFilmThickness, 0.0f);
    em.thinFilmIOR = max(m.thinFilmIOR, 1.0f);

    // Subsurface Scattering (exact Arnold aiStandardSurface blending: (1-trans)*((1-sss)*base + sss*SSS))
    float rawSssW = saturate(m.sssWeight);
    float3 sCol = saturate(graphSss);
    if (m.sssTexIdx >= 0 && rawSssW > 1e-4f) {
        sCol *= sampleMatTex(m.sssTexIdx, baseUv).rgb;
    }
    em.sssCol = saturate(sCol);
    em.sssMfp = max(m.sssRadius * max(m.sssScale, 0.0f), float3(0, 0, 0));
    em.sssAniso = clamp(m.sssAniso, -0.95f, 0.95f);
    float effSssW = rawSssW * (1.0f - met) * (1.0f - em.transmission);

    float3 baseDiff = bColHdr * clamp(m.baseWeight, 0.0f, 4.0f) * (1.0f - em.transmission) * (1.0f - rawSssW);
    // If SSS mean-free-path is near zero OR Fast Orbit Boost is active, fold directly into Lambertian diffuse (zero walk overhead!)
    if (effSssW > 1e-4f && (((gSceneFlags & 4u) != 0u) || max(em.sssMfp.r, max(em.sssMfp.g, em.sssMfp.b)) < 1e-4f)) {
        em.diffAlbedo = baseDiff + em.sssCol * effSssW;
        em.sssWeight = 0.0f;
    } else {
        em.diffAlbedo = baseDiff;
        em.sssWeight = effSssW;
    }

    em.rough = (sW > 0.01f || met > 0.01f || em.transmission > 0.01f) ? rough : 1.0f;
    em.alpha = max(rough * rough, 0.0015f);
    float tRough = clamp(rough + m.transExtraRough, 0.0f, 1.0f);
    em.transAlpha = max(tRough * tRough, 0.0015f);
    em.coatWeight = saturate(coatW);
    em.coatCol = graphCoat;
    float cr = clamp(graphCoatRough, 0.02f, 1.0f);
    em.coatAlpha = max(cr * cr, 0.002f);
    if (em.coatWeight > 0.05f) em.rough = min(em.rough, cr);
    em.coatIOR = max(m.coatIOR, 1.0f);
    float f0c = (em.coatIOR - 1.0f) / max(em.coatIOR + 1.0f, 1e-4f);
    em.coatF0 = f0c * f0c;
    em.emission = graphEmission * m.emissionWeight;
    if (m.emissionTexIdx >= 0 && m.emissionWeight > 0.0f) {
        int emissionMap = m.emissionTexIdx;
        // Keep band boundaries sharp: interpolate the input field across the
        // triangle first, then select its pre-evaluated textured color.
        bool filteredBand = false;
        if ((m.flags & 1024u) != 0 && uv1.y <= -16383.f && uv1.y >= -16412.f) {
            RtxWorldProjLayer bands = gProjLayers[(uint)m.pad2];
            float t = saturate(uv1.x);
            uint band = t < bands.color.x ? 0u : t < bands.color.y ? 1u : t < bands.color.z ? 2u : 3u;
            emissionMap = band == 0u ? bands.colorTexIdx : band == 1u ? bands.projTexIdx :
                          band == 2u ? bands.uvMaskTexIdx : (int)bands.alpha;
            filteredBand = (bands.flags & (1u << band)) != 0u;
        }
        if (filteredBand)
            em.emission *= bandMipSample(uint(emissionMap),baseUv,-uv1.y - 16384.f - 24.f);
        else
            em.emission *= sampleMatTex(emissionMap, baseUv).rgb;
    }
    em.unlit = ((m.flags & 8u) != 0u) || (m.baseWeight <= 1e-4f && sW <= 1e-4f && met <= 1e-4f && em.coatWeight <= 1e-4f && em.transmission <= 1e-4f && rawSssW <= 1e-4f);
    em.skipDirectShadow = false;
    if (!graphEmits && em.unlit && m.projLayerCount > 0u && m.emissionTexIdx < 0 && m.emissionWeight > 0.0f) {
        em.emission *= bColClamped;
    }
    return em;
}

float3 fresnelSchlick(float cosT, float3 F0) {
    float t = saturate(1.0f - cosT);
    float t2 = t * t;
    return F0 + (1.0f - F0) * (t2 * t2 * t);
}

// Exact unpolarized dielectric Fresnel (handles Total Internal Reflection when exiting high-IOR media!)
float fresnelDielectric(float cosI, float etaI, float etaT) {
    cosI = clamp(cosI, 0.0f, 1.0f);
    float eta = etaI / max(etaT, 1e-4f);
    float sinT2 = eta * eta * max(1.0f - cosI * cosI, 0.0f);
    if (sinT2 >= 1.0f) return 1.0f;
    float cosT = sqrt(max(1.0f - sinT2, 0.0f));
    float rParl = (etaT * cosI - etaI * cosT) / max(etaT * cosI + etaI * cosT, 1e-6f);
    float rPerp = (etaI * cosI - etaT * cosT) / max(etaI * cosI + etaT * cosT, 1e-6f);
    return saturate(0.5f * (rParl * rParl + rPerp * rPerp));
}

// Wyman-Sloan-Shirley (2013) piecewise-Gaussian CIE 1931 XYZ color matching functions (wl in nm)
float3 evalCieXyz(float wl) {
    float t1 = (wl - 442.0f) * ((wl < 442.0f) ? 0.0624f : 0.0374f);
    float t2 = (wl - 599.8f) * ((wl < 599.8f) ? 0.0264f : 0.0323f);
    float t3 = (wl - 501.1f) * ((wl < 501.1f) ? 0.0490f : 0.0382f);
    float x = 0.362f * exp(-0.5f * t1 * t1) + 1.056f * exp(-0.5f * t2 * t2) - 0.065f * exp(-0.5f * t3 * t3);
    float u1 = (wl - 568.8f) * ((wl < 568.8f) ? 0.0213f : 0.0247f);
    float u2 = (wl - 530.9f) * ((wl < 530.9f) ? 0.0613f : 0.0322f);
    float y = 0.821f * exp(-0.5f * u1 * u1) + 0.286f * exp(-0.5f * u2 * u2);
    float v1 = (wl - 437.0f) * ((wl < 437.0f) ? 0.0845f : 0.0278f);
    float v2 = (wl - 459.0f) * ((wl < 459.0f) ? 0.0385f : 0.0725f);
    float z = 1.217f * exp(-0.5f * v1 * v1) + 0.681f * exp(-0.5f * v2 * v2);
    return float3(x, y, z);
}

// White-balanced spectral sampling weight over [400, 700] nm: integral/300 == (1, 1, 1)
float3 evalSpectralWeightRGB(float wl) {
    float3 xyz = evalCieXyz(wl);
    float3 rgb = float3(
         3.2404542f * xyz.x - 1.5371385f * xyz.y - 0.4985314f * xyz.z,
        -0.9692660f * xyz.x + 1.8760108f * xyz.y + 0.0415560f * xyz.z,
         0.0556434f * xyz.x - 0.2040259f * xyz.y + 1.0572252f * xyz.z
    );
    return max(rgb, float3(0.0f, 0.0f, 0.0f)) * float3(1.707921f, 2.603977f, 2.762069f);
}

// Exact Arnold Abbe-number Cauchy chromatic dispersion: n(wl) using Fraunhofer C/d/F lines (nm)
float evalDispersiveIOR(float nd, float abbe, float wl) {
    if (abbe <= 1e-3f || wl <= 0.0f) return nd;
    // 1/486.13^2 - 1/656.27^2 = 1.909544e-6, 1/587.56^2 = 2.896649e-6
    float invWl2 = 1.0f / (wl * wl);
    float dn = ((nd - 1.0f) / max(abbe, 1.0f)) * ((invWl2 - 2.896649e-6f) / 1.909544e-6f);
    return max(nd + dn, 1.01f);
}

// Exact Airy thin-film interference reflectance (10-band CIE 1931 spectral integration; matches Arnold thinFilm!)
float3 evalThinFilmAiryRGB(float cos1, float n2, float n3, float thicknessNm, float metalness, float3 metalF0) {
    cos1 = clamp(cos1, 1e-4f, 1.0f);
    float n1 = 1.0f;
    float sin2_1 = max(1.0f - cos1 * cos1, 0.0f);
    float sin2_2 = (n1 / max(n2, 1.0f)) * (n1 / max(n2, 1.0f)) * sin2_1;
    if (sin2_2 >= 1.0f) return float3(1.0f, 1.0f, 1.0f);
    float cos2 = sqrt(max(1.0f - sin2_2, 0.0f));

    // Interface 1: air (n1=1) -> thin film (n2)
    float r12s = (n1 * cos1 - n2 * cos2) / max(n1 * cos1 + n2 * cos2, 1e-6f);
    float r12p = (n2 * cos1 - n1 * cos2) / max(n2 * cos1 + n1 * cos2, 1e-6f);

    // Interface 2: thin film (n2) -> substrate (dielectric n3 or conductor metalF0)
    float sin2_3 = (n2 / max(n3, 1.0f)) * (n2 / max(n3, 1.0f)) * sin2_2;
    bool tir23 = (sin2_3 >= 1.0f);
    float r23s = 0.0f, r23p = 0.0f;
    float phi23s = 0.0f, phi23p = 0.0f;
    if (!tir23) {
        float cos3 = sqrt(max(1.0f - sin2_3, 0.0f));
        r23s = (n2 * cos2 - n3 * cos3) / max(n2 * cos2 + n3 * cos3, 1e-6f);
        r23p = (n3 * cos2 - n2 * cos3) / max(n3 * cos2 + n2 * cos3, 1e-6f);
    } else {
        float cos3im = sqrt(max(sin2_3 - 1.0f, 0.0f));
        r23s = 1.0f;
        r23p = 1.0f;
        phi23s = -2.0f * atan2(n3 * cos3im, max(n2 * cos2, 1e-6f));
        phi23p = -2.0f * atan2(n2 * cos3im, max(n3 * cos2, 1e-6f));
    }

    float opd = 2.0f * n2 * thicknessNm * cos2;
    // 10 wavelengths uniformly spanning [415..685] nm with pre-normalized CIE XYZ -> sRGB weights (sum = 1,1,1)
    static const float kWls[10] = { 415.0f, 445.0f, 475.0f, 505.0f, 535.0f, 565.0f, 595.0f, 625.0f, 655.0f, 685.0f };
    float3 sumDiel = float3(0.0f, 0.0f, 0.0f);
    float3 sumW = float3(0.0f, 0.0f, 0.0f);
    float r12s2 = r12s * r12s;
    float r12p2 = r12p * r12p;
    float r23s2 = r23s * r23s;
    float r23p2 = r23p * r23p;
    [unroll]
    for (int i = 0; i < 10; ++i) {
        float wl = kWls[i];
        float3 xyz = evalCieXyz(wl);
        float3 wRgb = float3(
             3.2404542f * xyz.x - 1.5371385f * xyz.y - 0.4985314f * xyz.z,
            -0.9692660f * xyz.x + 1.8760108f * xyz.y + 0.0415560f * xyz.z,
             0.0556434f * xyz.x - 0.2040259f * xyz.y + 1.0572252f * xyz.z
        );
        float delta = TWO_PI * opd / wl;
        float cds = cos(delta + phi23s);
        float cdp = cos(delta + phi23p);
        float Rs = (r12s2 + r23s2 + 2.0f * r12s * r23s * cds) / max(1.0f + r12s2 * r23s2 + 2.0f * r12s * r23s * cds, 1e-6f);
        float Rp = (r12p2 + r23p2 + 2.0f * r12p * r23p * cdp) / max(1.0f + r12p2 * r23p2 + 2.0f * r12p * r23p * cdp, 1e-6f);
        sumDiel += (0.5f * (Rs + Rp)) * wRgb;
        sumW += wRgb;
    }
    float3 F_diel = saturate(sumDiel / max(sumW, float3(1e-5f, 1e-5f, 1e-5f)));
    if (metalness <= 1e-4f) return F_diel;
    // Conductor substrate interference approximation (phase shift pi at film->metal boundary)
    float3 r23m = -sqrt(clamp(metalF0, float3(0.01f, 0.01f, 0.01f), float3(0.999f, 0.999f, 0.999f)));
    float3 r23m2 = r23m * r23m;
    float3 r12avg = float3(0.5f * (r12s + r12p), 0.5f * (r12s + r12p), 0.5f * (r12s + r12p));
    float3 r12avg2 = float3(0.5f * (r12s2 + r12p2), 0.5f * (r12s2 + r12p2), 0.5f * (r12s2 + r12p2));
    float3 cosMet = cos(TWO_PI * opd / float3(615.0f, 540.0f, 460.0f));
    float3 F_met = saturate((r12avg2 + r23m2 + 2.0f * r12avg * r23m * cosMet) / max(1.0f + r12avg2 * r23m2 + 2.0f * r12avg * r23m * cosMet, 1e-5f));
    return lerp(F_diel, F_met, metalness);
}

float3 sampleHenyeyGreenstein(float3 dIn, float g, float2 xi) {
    float cosT;
    if (abs(g) < 1e-3f) {
        cosT = 1.0f - 2.0f * xi.x;
    } else {
        float sqr = (1.0f - g * g) / max(1.0f - g + 2.0f * g * xi.x, 1e-5f);
        cosT = (1.0f + g * g - sqr * sqr) / (2.0f * g);
    }
    cosT = clamp(cosT, -1.0f, 1.0f);
    float sinT = sqrt(max(1.0f - cosT * cosT, 0.0f));
    float phi = TWO_PI * xi.y;
    float3 T, B;
    buildOrthonormalBasis(dIn, T, B);
    return normalize(T * (sinT * cos(phi)) + B * (sinT * sin(phi)) + dIn * cosT);
}

float evalHenyeyGreenstein(float cosT, float g) {
    float g2 = g * g;
    float denom = max(1.0f + g2 - 2.0f * g * cosT, 1e-4f);
    return (1.0f - g2) / (4.0f * PI * denom * sqrt(denom));
}

float3 sampleCosineHemisphere(float3 N, float2 xi) {
    float3 T, B;
    buildOrthonormalBasis(N, T, B);
    float r = sqrt(max(xi.x, 0.0f));
    float phi = TWO_PI * xi.y;
    return normalize(T * (r * cos(phi)) + B * (r * sin(phi)) + N * sqrt(max(0.0f, 1.0f - xi.x)));
}

// Exact Arnold Standard Surface Fresnel: supports Airy Thin-Film Iridescence + dielectric/conductor Fresnel
float3 evalArnoldFresnel(EvalMat em, float cosT) {
    if (em.thinFilmThickness > 1e-3f) {
        float3 F_irid = evalThinFilmAiryRGB(cosT, em.thinFilmIOR, em.specIOR, em.thinFilmThickness, em.metalness, em.baseCol);
        return lerp(F_irid * em.specColor * em.specWeight, F_irid, em.metalness);
    }
    float fd = (em.transmission > 1e-4f || em.specIOR <= 1.001f)
        ? fresnelDielectric(cosT, 1.0f, em.specIOR)
        : fresnelSchlick(cosT, float3(em.f0s, em.f0s, em.f0s)).r;
    float3 F_diel = float3(fd, fd, fd) * em.specColor * em.specWeight;
    float3 F_met = fresnelSchlick(cosT, em.baseCol);
    return lerp(F_diel, F_met, em.metalness);
}

float D_GGX(float ndoth, float alpha) {
    float a2 = alpha * alpha;
    float d = ndoth * ndoth * (a2 - 1.0f) + 1.0f;
    return a2 / max(PI * d * d, 1e-7f);
}

float G1_GGX(float ndotv, float alpha) {
    float a2 = alpha * alpha;
    return 2.0f * ndotv / max(ndotv + sqrt(a2 + (1.0f - a2) * ndotv * ndotv), 1e-6f);
}

// Heitz VNDF importance sampling in local space (+Z = N)
float3 sampleGGXVNDF(float3 Ve, float alpha, float2 xi) {
    float3 Vh = normalize(float3(alpha * Ve.x, alpha * Ve.y, Ve.z));
    float lensq = Vh.x * Vh.x + Vh.y * Vh.y;
    float3 T1 = (lensq > 1e-10f) ? (float3(-Vh.y, Vh.x, 0.0f) * rsqrt(lensq)) : float3(1, 0, 0);
    float3 T2 = cross(Vh, T1);
    float r = sqrt(max(xi.x, 0.0f));
    float phi = TWO_PI * xi.y;
    float t1 = r * cos(phi);
    float t2 = r * sin(phi);
    float s = 0.5f * (1.0f + Vh.z);
    t2 = (1.0f - s) * sqrt(max(1.0f - t1 * t1, 0.0f)) + s * t2;
    float3 Nh = t1 * T1 + t2 * T2 + sqrt(max(0.0f, 1.0f - t1 * t1 - t2 * t2)) * Vh;
    return normalize(float3(alpha * Nh.x, alpha * Nh.y, max(0.0f, Nh.z)));
}

void computeLobeProbs(
    EvalMat em, float ndotv,
    out float pCoat, out float pSpec, out float pTrans, out float pSss, out float pDiff
) {
    float fcScalar = (em.coatWeight > 0.0f && em.coatIOR > 1.001f) ? (em.coatWeight * fresnelDielectric(ndotv, 1.0f, em.coatIOR)) : 0.0f;
    float wCoat = fcScalar;
    float3 F = evalArnoldFresnel(em, ndotv);
    float fLum = luminance(F);
    float wSpec = (1.0f - wCoat) * fLum;
    float under = (1.0f - wCoat) * (1.0f - em.metalness) * saturate(1.0f - fLum);
    float wTrans = (em.transmission > 1e-4f) ? (under * em.transmission * max(luminance(em.transColor), 0.30f)) : 0.0f;
    float wSss   = (em.sssWeight > 1e-4f)    ? (under * em.sssWeight * max(luminance(em.sssCol), 0.30f)) : 0.0f;
    float wDiff  = under * luminance(em.diffAlbedo);

    // Unbiased importance-sampling floors to prevent extreme firefly weights on grazing/low-F0 dielectrics
    float baseSum = wCoat + wSpec + wTrans + wSss + wDiff + 1e-4f;
    if (em.coatWeight > 0.01f && em.coatIOR > 1.001f) wCoat = max(wCoat, 0.12f * baseSum);
    if ((em.specWeight > 0.01f && (abs(em.specIOR - 1.0f) > 0.001f || em.thinFilmThickness > 1e-3f)) || em.metalness > 0.01f) wSpec = max(wSpec, 0.20f * baseSum);
    if (em.transmission > 0.01f) wTrans = max(wTrans, 0.25f * baseSum * em.transmission);
    if (em.sssWeight > 0.01f) wSss = max(wSss, 0.35f * baseSum * em.sssWeight);

    float sum = wCoat + wSpec + wTrans + wSss + wDiff;
    if (sum < 1e-5f) {
        pCoat = 0.0f; pSpec = 0.0f; pTrans = 0.0f; pSss = 0.0f; pDiff = 1.0f;
    } else {
        float invS = 1.0f / sum;
        pCoat  = wCoat * invS;
        pSpec  = wSpec * invS;
        pTrans = wTrans * invS;
        pSss   = wSss * invS;
        pDiff  = wDiff * invS;
    }
}

void evalBSDFSplit(EvalMat em, float3 N, float3 V, float3 L, out float3 specTerm, out float3 diffTerm, out float pdf) {
    specTerm = float3(0, 0, 0);
    diffTerm = float3(0, 0, 0);
    pdf = 0.0f;
    float ndotl = dot(N, L);
    float ndotv = max(dot(N, V), 1e-4f);
    if (ndotl <= 0.0f) return;

    float3 H = normalize(V + L);
    float ndoth = max(dot(N, H), 0.0f);
    float vdoth = max(dot(V, H), 0.0f);

    float pCoat, pSpec, pTrans, pSss, pDiff;
    computeLobeProbs(em, ndotv, pCoat, pSpec, pTrans, pSss, pDiff);

    float3 coatF = float3(0, 0, 0);
    float3 coatAtten = float3(1, 1, 1);
    float pdfCoat = 0.0f;
    if (em.coatWeight > 0.0f && em.coatIOR > 1.001f) {
        float fc = fresnelDielectric(vdoth, 1.0f, em.coatIOR) * em.coatWeight;
        float3 Fc = float3(fc, fc, fc);
        coatAtten = 1.0f - Fc;
        float Dc = D_GGX(ndoth, em.coatAlpha);
        float Gc = G1_GGX(ndotv, em.coatAlpha) * G1_GGX(ndotl, em.coatAlpha);
        coatF = Fc * em.coatCol * (Dc * Gc / max(4.0f * ndotv * ndotl, 1e-6f));
        pdfCoat = (Dc * G1_GGX(ndotv, em.coatAlpha)) / max(4.0f * ndotv, 1e-6f);
    }

    float3 specF = float3(0, 0, 0);
    float pdfSpec = 0.0f;
    float3 F = evalArnoldFresnel(em, vdoth);
    if (em.specWeight > 0.0f || em.metalness > 0.0f) {
        float D = D_GGX(ndoth, em.alpha);
        float G = G1_GGX(ndotv, em.alpha) * G1_GGX(ndotl, em.alpha);
        specF = F * (D * G / max(4.0f * ndotv * ndotl, 1e-6f));
        pdfSpec = (D * G1_GGX(ndotv, em.alpha)) / max(4.0f * ndotv, 1e-6f);
    }

    float3 kD = saturate(1.0f - F) * (1.0f - em.metalness);
    float3 diffF = kD * em.diffAlbedo * INV_PI;
    float pdfDiff = ndotl * INV_PI;

    pdf = pCoat * pdfCoat + pSpec * pdfSpec + pDiff * pdfDiff;
    specTerm = coatF + coatAtten * specF;
    diffTerm = coatAtten * diffF;
}

float3 evalBSDF(EvalMat em, float3 N, float3 V, float3 L, out float pdf) {
    float3 specT, diffT;
    evalBSDFSplit(em, N, V, L, specT, diffT, pdf);
    return specT + diffT;
}

// lobeType: 0=diffuse, 1=spec/coat, 2=transmission (refraction), 3=random-walk SSS
bool sampleBSDF(
    EvalMat em, float3 N, float3 V, inout uint rng, inout float rayLambda, float qmcWlU,
    bool useQmcBsdf, float uLobeQmc, float2 xiQmc,
    out float3 L, out float3 weight, out float pdf, out uint lobeType, out float sampledIor
) {
    sampledIor = em.specIOR;
    float ndotv = max(dot(N, V), 1e-4f);
    float pCoat, pSpec, pTrans, pSss, pDiff;
    computeLobeProbs(em, ndotv, pCoat, pSpec, pTrans, pSss, pDiff);

    float3 T, B;
    buildOrthonormalBasis(N, T, B);
    float3 Vlocal = float3(dot(V, T), dot(V, B), ndotv);

    float uLobe = useQmcBsdf ? uLobeQmc : rand01(rng);
    float2 xi = useQmcBsdf ? xiQmc : rand2(rng);

    if (uLobe < pCoat && pCoat > 0.0f) {
        float3 Hlocal = sampleGGXVNDF(Vlocal, em.coatAlpha, xi);
        float3 H = normalize(T * Hlocal.x + B * Hlocal.y + N * Hlocal.z);
        L = reflect(-V, H);
        lobeType = 1u;
    } else if (uLobe < pCoat + pSpec && pSpec > 0.0f) {
        float3 Hlocal = sampleGGXVNDF(Vlocal, em.alpha, xi);
        float3 H = normalize(T * Hlocal.x + B * Hlocal.y + N * Hlocal.z);
        L = reflect(-V, H);
        lobeType = 1u;
    } else if (uLobe < pCoat + pSpec + pTrans && pTrans > 0.0f) {
        // GGX VNDF dielectric refraction (into solid or thin-walled sheet)
        lobeType = 2u;
        float3 Hlocal = sampleGGXVNDF(Vlocal, em.transAlpha, xi);
        float3 H = normalize(T * Hlocal.x + B * Hlocal.y + N * Hlocal.z);
        float vdoth = max(dot(V, H), 1e-4f);
        float fcS = (em.coatWeight > 0.0f && em.coatIOR > 1.001f) ? (fresnelDielectric(vdoth, 1.0f, em.coatIOR) * em.coatWeight) : 0.0f;
        float3 Fc = float3(fcS, fcS, fcS);
        float3 Fs = evalArnoldFresnel(em, vdoth);
        float3 transFactor = saturate(1.0f - Fc) * saturate(1.0f - Fs) * (1.0f - em.metalness) * em.transmission;
        if (em.thinWalled) {
            // Exact Arnold thin-walled microfacet transmission: reflect across H then mirror across macro-normal N
            float3 R = reflect(-V, H);
            float rn = dot(R, N);
            L = (rn > 1e-4f) ? normalize(R - 2.0f * rn * N) : -V;
            weight = transFactor * em.transColor / max(pTrans, 1e-5f);
            pdf = -1.0f;
            return true;
        }
        if (em.specIOR <= 1.001f) {
            // Exact Arnold IOR == 1.0 (air-to-air): passes straight through without bending or entering a solid dielectric
            L = -V;
            float3 tint = (em.transDepth <= 1e-5f) ? em.transColor : float3(1.0f, 1.0f, 1.0f);
            weight = transFactor * tint / max(pTrans, 1e-5f);
            pdf = -1.0f;
            return true;
        }
        // Chromatic Dispersion (Arnold transmissionDispersion Abbe number): hero-wavelength spectral sampling
        float3 dispWeight = float3(1.0f, 1.0f, 1.0f);
        float effIor = em.specIOR;
        if (em.transDispersion > 1e-3f) {
            if (rayLambda <= 0.0f) {
                rayLambda = 400.0f + 300.0f * qmcWlU;
                dispWeight = evalSpectralWeightRGB(rayLambda);
            }
            effIor = evalDispersiveIOR(em.specIOR, em.transDispersion, rayLambda);
            sampledIor = effIor;
            if (em.thinFilmThickness <= 1e-3f) {
                float fdDisp = fresnelDielectric(vdoth, 1.0f, effIor);
                float3 FsDisp = float3(fdDisp, fdDisp, fdDisp) * em.specColor * em.specWeight;
                transFactor = saturate(1.0f - Fc) * saturate(1.0f - FsDisp) * (1.0f - em.metalness) * em.transmission;
            }
        }
        float eta = 1.0f / effIor;
        float3 refr = refract(-V, H, eta);
        if (dot(refr, refr) < 1e-6f) {
            // Rare grazing microfacet TIR fallback -> treat as glossy reflection
            L = reflect(-V, H);
            lobeType = 1u;
        } else {
            L = normalize(refr);
            // Multiply by transColor ONLY when transDepth == 0 (surface tint, e.g. Jade);
            // when transDepth > 0 (e.g. Honey), interior Beer-Lambert + volume scatter applies exact color!
            float3 tint = (em.transDepth <= 1e-5f) ? em.transColor : float3(1.0f, 1.0f, 1.0f);
            weight = transFactor * tint * dispWeight / max(pTrans, 1e-5f);
            pdf = -1.0f;
            return true;
        }
    } else if (uLobe < pCoat + pSpec + pTrans + pSss && pSss > 0.0f) {
        // 3D Hardware Random-Walk Subsurface Scattering entry
        lobeType = 3u;
        float fcS = (em.coatWeight > 0.0f && em.coatIOR > 1.001f) ? (fresnelDielectric(ndotv, 1.0f, em.coatIOR) * em.coatWeight) : 0.0f;
        float3 Fc = float3(fcS, fcS, fcS);
        float3 Fs = evalArnoldFresnel(em, ndotv);
        L = sampleCosineHemisphere(-N, xi);
        weight = saturate(1.0f - Fc) * saturate(1.0f - Fs) * (1.0f - em.metalness) * em.sssWeight / max(pSss, 1e-5f);
        pdf = -1.0f;
        return true;
    } else {
        // Cosine-weighted hemisphere diffuse
        L = sampleCosineHemisphere(N, xi);
        lobeType = 0u;
    }

    float ndotl = dot(N, L);
    if (ndotl <= 1e-5f) {
        weight = float3(0, 0, 0);
        pdf = 0.0f;
        return false;
    }

    float3 f = evalBSDF(em, N, V, L, pdf);
    if (pdf <= 1e-7f) {
        weight = float3(0, 0, 0);
        return false;
    }
    weight = f * (ndotl / pdf);
    return true;
}

float evalLightDecay(float4 d, float dist) {
    float a = 1.0f;
    if (d.x >= 0.0f) {
        if (d.y > d.x + 1e-5f) a *= saturate((dist - d.x) / (d.y - d.x));
        else if (dist < d.x) return 0.0f;
    }
    if (d.z >= 0.0f) {
        if (d.w > d.z + 1e-5f) a *= 1.0f - saturate((dist - d.z) / (d.w - d.z));
        else if (dist >= d.z) return 0.0f;
    }
    return a;
}

// Exact Arnold quad_light roundness + soft_edge mask (including aiNormalize energy conservation!)
float evalQuadSoftShape(RtxLight lt, float su, float sv) {
    if (lt.quadShapePacked == 0u) return 1.0f;
    float r = float(lt.quadShapePacked & 0xFFFFu) * (1.0f / 65535.0f);
    float s = float(lt.quadShapePacked >> 16u) * (1.0f / 65535.0f);
    if (r <= 1e-4f && s <= 1e-4f) return 1.0f;

    float ax = abs(su) / max(lt.extra.x, 1e-5f);
    float ay = abs(sv) / max(lt.extra.y, 1e-5f);
    bool isNorm = ((lt.flags & 4u) != 0u);

    float w = 1.0f;
    float areaFrac = 1.0f;
    if (r <= 1e-4f) {
        if (ax > 1.0f || ay > 1.0f) return 0.0f;
        float fx = (s > 1e-4f) ? smoothstep(0.0f, s, 1.0f - ax) : 1.0f;
        float fy = (s > 1e-4f) ? smoothstep(0.0f, s, 1.0f - ay) : 1.0f;
        w = fx * fy;
        float f1d = 1.0f - 0.5f * s;
        areaFrac = f1d * f1d;
    } else {
        float b = 1.0f - r;
        float2 q = float2(ax, ay) - float2(b, b);
        float sd = length(max(q, float2(0.0f, 0.0f))) + min(max(q.x, q.y), 0.0f) - r;
        if (sd >= 0.0f) return 0.0f;
        float distIn = -sd;
        w = (s > 1e-4f) ? smoothstep(0.0f, s, distIn) : 1.0f;
        float geomFrac = 1.0f - (1.0f - 0.25f * PI) * r * r;
        float softFrac = 1.0f - s + 0.30f * s * s;
        areaFrac = geomFrac * softFrac;
    }
    return isNorm ? (w / max(areaFrac, 0.12f)) : w;
}

float3 evalQuadColorTex(RtxLight lt, float su, float sv) {
    if (lt.goboTexIdx < 0) return float3(1.0f, 1.0f, 1.0f);
    float u = saturate(su / max(2.0f * lt.extra.x, 1e-5f) + 0.5f);
    float v = saturate(sv / max(2.0f * lt.extra.y, 1e-5f) + 0.5f);
    return max(sampleMatTex(lt.goboTexIdx, float2(u, v)).rgb, float3(0.0f, 0.0f, 0.0f));
}

// Exact area-weighted triangle CDF sampler for Arnold aiMeshLight / mesh_light (type == 4u)
bool sampleMeshLight(RtxLight lt, float3 pos, float3 xi, out float3 outL, out float outDist, out float3 outLi, out float outPdf) {
    outL = float3(0.0f, 1.0f, 0.0f);
    outDist = 1e15f;
    outLi = float3(0.0f, 0.0f, 0.0f);
    outPdf = 0.0f;
    uint firstTri = (uint)(lt.extra.x + 0.5f);
    uint triCount = (uint)(lt.extra.y + 0.5f);
    if (triCount == 0u) return false;
    uint lo = 0u;
    uint hi = triCount - 1u;
    float target = clamp(xi.z, 0.0f, 0.9999999f);
    [loop]
    while (lo < hi) {
        uint mid = (lo + hi) >> 1u;
        if (gMeshLightTris[firstTri + mid].cdf < target) lo = mid + 1u;
        else hi = mid;
    }
    RtxMeshLightTri tri = gMeshLightTris[firstTri + lo];
    float su = sqrt(max(xi.x, 0.0f));
    float b0 = 1.0f - su;
    float b1 = xi.y * su;
    float b2 = max(0.0f, 1.0f - b0 - b1);
    float3 sp = tri.p0 * b0 + tri.p1 * b1 + tri.p2 * b2;
    float3 rawN = cross(tri.p1 - tri.p0, tri.p2 - tri.p0);
    float lenN = length(rawN);
    if (lenN <= 1e-10f) return false;
    float3 triN = rawN / lenN;
    float3 toL = sp - pos;
    float d2 = max(dot(toL, toL), 1e-6f);
    float dist = sqrt(d2);
    float3 L = toL / dist;
    float cosL = dot(-L, triN);
    if (cosL <= 1e-5f) return false;
    float3 texCol = float3(1.0f, 1.0f, 1.0f);
    if (lt.goboTexIdx >= 0) {
        float2 uv = unpackHalf2(tri.uv0) * b0 + unpackHalf2(tri.uv1) * b1 + unpackHalf2(tri.uv2) * b2;
        texCol = max(sampleMatTex(lt.goboTexIdx, uv).rgb, float3(0.0f, 0.0f, 0.0f));
    }
    float totalArea = max(lt.extra.w, 1e-4f);
    bool isNorm = ((lt.flags & 4u) != 0u);
    outL = L;
    outDist = dist;
    outLi = texCol * (isNorm ? (cosL / d2) : (totalArea * cosL / d2));
    outPdf = d2 / max(totalArea * cosL, 1e-8f);
    return true;
}

// Urena et al. (EGSR 2013) solid-angle spherical-rectangle sampler for planar quad lights:
// eliminates extreme 1/d^2 fireflies & bias when a large area light sits millimeters above a surface.
struct SphQuad {
    float3 o;
    float3 x, y, z;
    float z0, z0sq;
    float x0, y0, y0sq;
    float x1, y1, y1sq;
    float b0, b1, b0sq, k;
    float S;
};

SphQuad initSphQuad(float3 pos, float3 qCenter, float3 axisU, float3 axisV, float halfW, float halfH) {
    SphQuad sq;
    sq.o = pos;
    sq.x = axisU;
    sq.y = axisV;
    sq.z = cross(sq.x, sq.y);
    float3 s = qCenter - axisU * halfW - axisV * halfH;
    float3 d = s - pos;
    sq.x0 = dot(d, sq.x);
    sq.y0 = dot(d, sq.y);
    sq.z0 = dot(d, sq.z);
    if (sq.z0 > 0.0f) {
        sq.z0 = -sq.z0;
        sq.z = -sq.z;
    }
    sq.z0sq = sq.z0 * sq.z0;
    sq.x1 = sq.x0 + 2.0f * halfW;
    sq.y1 = sq.y0 + 2.0f * halfH;
    sq.y0sq = sq.y0 * sq.y0;
    sq.y1sq = sq.y1 * sq.y1;

    float3 v00 = float3(sq.x0, sq.y0, sq.z0);
    float3 v01 = float3(sq.x0, sq.y1, sq.z0);
    float3 v10 = float3(sq.x1, sq.y0, sq.z0);
    float3 v11 = float3(sq.x1, sq.y1, sq.z0);

    float3 n0 = normalize(cross(v00, v10));
    float3 n1 = normalize(cross(v10, v11));
    float3 n2 = normalize(cross(v11, v01));
    float3 n3 = normalize(cross(v01, v00));

    float g0 = acos(clamp(-dot(n0, n1), -1.0f, 1.0f));
    float g1 = acos(clamp(-dot(n1, n2), -1.0f, 1.0f));
    float g2 = acos(clamp(-dot(n2, n3), -1.0f, 1.0f));
    float g3 = acos(clamp(-dot(n3, n0), -1.0f, 1.0f));

    sq.b0 = n0.z;
    sq.b1 = n2.z;
    sq.b0sq = sq.b0 * sq.b0;
    sq.k = 2.0f * PI - g2 - g3;
    sq.S = max(g0 + g1 - sq.k, 0.0f);
    return sq;
}

float3 sampleSphQuad(SphQuad sq, float2 xi, float halfW, float halfH, out float su, out float sv) {
    float au = xi.x * sq.S + sq.k;
    float sinAu = sin(au);
    float cosAu = cos(au);
    float fu = (cosAu * sq.b0 - sq.b1) / ((abs(sinAu) > 1e-6f) ? sinAu : ((sinAu >= 0.0f) ? 1e-6f : -1e-6f));
    float cu = clamp(rsqrt(max(fu * fu + sq.b0sq, 1e-12f)) * ((fu > 0.0f) ? 1.0f : -1.0f), -1.0f, 1.0f);
    float xu = -(cu * sq.z0) / max(sqrt(max(1.0f - cu * cu, 0.0f)), 1e-6f);
    xu = clamp(xu, sq.x0, sq.x1);
    float dVal = sqrt(xu * xu + sq.z0sq);
    float h0 = sq.y0 / sqrt(dVal * dVal + sq.y0sq);
    float h1 = sq.y1 / sqrt(dVal * dVal + sq.y1sq);
    float hv = h0 + xi.y * (h1 - h0);
    float hv2 = hv * hv;
    float yv = (hv2 < 1.0f - 1e-7f) ? (hv * dVal * rsqrt(1.0f - hv2)) : sq.y1;
    yv = clamp(yv, sq.y0, sq.y1);
    su = (xu - sq.x0) - halfW;
    sv = (yv - sq.y0) - halfH;
    return sq.o + xu * sq.x + yv * sq.y + sq.z0 * sq.z;
}

// --- Direct Analytical Light Evaluation (Exact Arnold Units + Quad Area MIS + Zero-Spill Stratified Ring Sampling) ---
float evalLightImportanceW(RtxLight cand, float3 pos, float3 N, bool isPrimary) {
    if (!isPrimary && cand.indirectScale <= 1e-5f) return 0.0f;
    float ds = ((cand.flags & 1u) != 0u) ? cand.diffScale : 0.0f;
    float ss = ((cand.flags & 2u) != 0u) ? cand.specScale : 0.0f;
    if (ds <= 1e-5f && ss <= 1e-5f) return 0.0f;
    float basePower = luminance(cand.colorInt) * (isPrimary ? 1.0f : cand.indirectScale) * max(ds, ss);
    if (basePower <= 1e-7f) return 0.0f;
    if (cand.type == 0u) {
        float nd = dot(N, normalize(cand.dir));
        // RIS must retain cones straddling a grazing surface even if their
        // center lies below the horizon. The sampled direction decides N.L.
        if (cand.extra.y > 0.0f && nd < cand.extra.y)
            nd = max(0.0f, 0.5f * (nd + cand.extra.y));
        return (nd > 0.0f) ? (basePower * nd) : 0.0f;
    }
    float3 toC = cand.pos - pos;
    float d2 = max(dot(toC, toC), 1e-3f);
    float dist = sqrt(d2);
    float3 lDirApprox = toC / dist;
    float nd = dot(N, lDirApprox);
    if (cand.type == 3u) {
        float3 qN = normalize(cand.dir);
        float3 dPos = pos - cand.pos;
        float h = dot(dPos, qN);
        if (h <= 1e-4f) return 0.0f;
        // Closest point on the quad gives conservative distance and emission angle bounds
        float pu = clamp(dot(dPos, cand.axisU), -cand.extra.x, cand.extra.x);
        float pv = clamp(dot(dPos, cand.axisV), -cand.extra.y, cand.extra.y);
        float3 nearToL = (cand.pos + cand.axisU * pu + cand.axisV * pv) - pos;
        float nearD2 = max(dot(nearToL, nearToL), 1e-3f);
        float nearDist = sqrt(nearD2);
        float farDist = dist + length(float2(cand.extra.x, cand.extra.y));
        float dec = 1.0f;
        if (cand.decay.z >= 0.0f) {
            if (cand.decay.w > cand.decay.z + 1e-5f) {
                if (nearDist >= cand.decay.w) return 0.0f;
                dec *= 1.0f - saturate((nearDist - cand.decay.z) / (cand.decay.w - cand.decay.z));
            } else if (nearDist >= cand.decay.z) {
                return 0.0f;
            }
        }
        if (cand.decay.x >= 0.0f) {
            if (cand.decay.y > cand.decay.x + 1e-5f) {
                dec *= saturate((farDist - cand.decay.x) / (cand.decay.y - cand.decay.x));
            } else if (farDist < cand.decay.x) {
                return 0.0f;
            }
        }
        if (dec <= 1e-5f) return 0.0f;
        float cosL = max(dot(-lDirApprox, qN), 0.0f);
        float cosLMax = max(h / nearDist, 0.0f);
        float spread = clamp(cand.extra.z, 0.005f, 1.0f);
        float spreadAtten = 1.0f;
        if (spread < 0.999f) {
            // Match Arnold's smooth cos^spreadP quad spread (never hard-cut moderate spreads like 0.4)
            float invS = (1.0f / spread) - 1.0f;
            float spreadP = invS * invS;
            float spreadNorm = 0.5f * (spreadP + 2.0f);
            if (spreadP >= 12.0f) {
                float minCos = clamp(exp(-9.21f / spreadP), 0.01f, 0.9999f);
                if (cosLMax <= minCos) return 0.0f;
            }
            float cosEval = max(cosL, cosLMax);
            spreadAtten = spreadNorm * pow(max(cosEval, 1e-3f), spreadP);
        }
        nd = max(max(nd, dot(N, nearToL / nearDist)), 0.1f);
        bool isNorm = ((cand.flags & 4u) != 0u);
        float areaMul = isNorm ? 1.0f : max(cand.extra.w, 1e-4f);
        return basePower * dec * spreadAtten * areaMul * nd * max(max(cosL, cosLMax), 0.08f) / max(nearD2, max(cand.extra.w, 1e-2f));
    }
    float dec = 1.0f;
    if (cand.decay.w > cand.decay.z + 1e-5f) {
        float farB = cand.decay.w + ((cand.type == 4u) ? cand.radius : 0.0f);
        if (dist >= farB) return 0.0f;
        dec = evalLightDecay(cand.decay, max(dist - ((cand.type == 4u) ? 0.5f * cand.radius : 0.0f), 0.0f));
        if (dec <= 1e-5f) return 0.0f;
    } else if (cand.decay.y > cand.decay.x + 1e-5f) {
        dec = evalLightDecay(cand.decay, dist);
        if (dec <= 1e-5f) return 0.0f;
    }
    if (cand.type == 4u) {
        nd = max(nd, 0.15f);
        bool isNorm = ((cand.flags & 4u) != 0u);
        float areaMul = isNorm ? 1.0f : max(cand.extra.w, 1e-4f);
        return basePower * dec * areaMul * nd / max(d2, max(cand.radius * cand.radius, 1e-2f));
    }
    if (nd <= 0.0f) return 0.0f;
    if (cand.type == 2u) {
        float cosT = dot(-lDirApprox, normalize(cand.dir));
        if (cosT <= cand.extra.x) return 0.0f;
        float atten = (cand.extra.y > cand.extra.x + 1e-5f) ? smoothstep(cand.extra.x, cand.extra.y, cosT) : 1.0f;
        if (cand.extra.z > 1e-4f) atten *= pow(max(cosT, 0.0f), cand.extra.z);
        return basePower * dec * atten * nd / max(d2, cand.radius * cand.radius + 1e-3f);
    }
    return basePower * dec * nd / max(d2, cand.radius * cand.radius + 1e-3f);
}

void evalAnalyticalLightsSplit(
    EvalMat em, float3 pos, float3 geomN, float3 N, float3 V, uint objId,
    float2 qmcAreaXi, bool useQmc, bool evalAllPrimary, bool canBounceDiff, bool canBounceSpec,
    bool inVolMesh, uint volMeshMatId, inout uint rng,
    out float3 outDiff, out float3 outSpec
) {
    outDiff = float3(0, 0, 0);
    outSpec = float3(0, 0, 0);
    if (gLightCount == 0u) return;

    uint maxEval = evalAllPrimary
        ? (((gSceneFlags & 2u) != 0u) ? 4u : ((gSppThisFrame >= 4u) ? 6u : 8u))
        : 2u;

    // Compact evaluation list:
    //  - Small light counts (<= maxEval): evaluate ALL lights directly (scale = 1.0)
    //  - Primary bounce with many lights (> maxEval, e.g. 43 corridor lamps):
    //      Top-4 highest power/distance/angle lights evaluated DETERMINISTICALLY (scale = 1.0, zero variance!)
    //      + 2 independent weighted RIS reservoirs over all remaining lights (100% unbiased!)
    //  - Indirect bounce with >2 lights: single weighted RIS reservoir (1 shadow ray!)
    bool useIndirectRis = (!evalAllPrimary && gLightCount > 2u);
    bool usePrimaryRis  = (evalAllPrimary && gLightCount > maxEval);

    uint evalIds[8];
    float evalScales[8];
    uint evalCount = 0u;
    uint bestPrimaryIdx = 0xFFFFFFFFu;

    if (useIndirectRis) {
        float wSum = 0.0f;
        float wPicked = 0.0f;
        uint risWinner = 0u;
        bool hasWinner = false;
        [loop]
        for (uint li = 0u; li < gLightCount; ++li) {
            if (!isLightLinked(objId, li)) continue;
            float w = evalLightImportanceW(gLights[li], pos, N, false);
            if (w > 1e-8f) {
                wSum += w;
                if (rand01(rng) * wSum < w) {
                    risWinner = li;
                    wPicked = w;
                    hasWinner = true;
                }
            }
        }
        if (!hasWinner || wPicked <= 1e-8f) return;
        evalIds[0] = risWinner;
        evalScales[0] = wSum / wPicked;
        evalCount = 1u;
    } else if (usePrimaryRis) {
        uint topIdx[4] = { 0xFFFFFFFFu, 0xFFFFFFFFu, 0xFFFFFFFFu, 0xFFFFFFFFu };
        float topW[4]  = { 0.0f, 0.0f, 0.0f, 0.0f };
        uint resIdx0 = 0xFFFFFFFFu, resIdx1 = 0xFFFFFFFFu;
        float resW0 = 0.0f, resW1 = 0.0f;
        float wSumRest = 0.0f;
        uint restCount = 0u;

        [loop]
        for (uint li = 0u; li < gLightCount; ++li) {
            if (!isLightLinked(objId, li)) continue;
            float w = evalLightImportanceW(gLights[li], pos, N, true);
            if (w <= 1e-8f) continue;

            // Find current minimum slot in Top-4
            uint minK = 0u;
            float minW = topW[0];
            if (topW[1] < minW) { minK = 1u; minW = topW[1]; }
            if (topW[2] < minW) { minK = 2u; minW = topW[2]; }
            if (topW[3] < minW) { minK = 3u; minW = topW[3]; }

            uint feedIdx = li;
            float feedW = w;
            if (w > minW) {
                feedIdx = topIdx[minK];
                feedW = minW;
                topIdx[minK] = li;
                topW[minK] = w;
            }
            if (feedW > 1e-8f && feedIdx != 0xFFFFFFFFu) {
                wSumRest += feedW;
                ++restCount;
                if (rand01(rng) * wSumRest < feedW) { resIdx0 = feedIdx; resW0 = feedW; }
                if (rand01(rng) * wSumRest < feedW) { resIdx1 = feedIdx; resW1 = feedW; }
            }
        }

        float bestW = 0.0f;
        [unroll]
        for (uint tk = 0u; tk < 4u; ++tk) {
            if (topIdx[tk] != 0xFFFFFFFFu) {
                if (topW[tk] > bestW) { bestW = topW[tk]; bestPrimaryIdx = topIdx[tk]; }
                evalIds[evalCount] = topIdx[tk];
                evalScales[evalCount] = 1.0f;
                ++evalCount;
            }
        }
        if (wSumRest > 1e-8f && restCount > 0u) {
            if (restCount == 1u) {
                if (resIdx0 != 0xFFFFFFFFu && resW0 > 1e-8f) {
                    evalIds[evalCount] = resIdx0;
                    evalScales[evalCount] = wSumRest / resW0;
                    ++evalCount;
                }
            } else {
                if (resIdx0 != 0xFFFFFFFFu && resW0 > 1e-8f) {
                    evalIds[evalCount] = resIdx0;
                    evalScales[evalCount] = 0.5f * (wSumRest / resW0);
                    ++evalCount;
                }
                if (resIdx1 != 0xFFFFFFFFu && resW1 > 1e-8f) {
                    evalIds[evalCount] = resIdx1;
                    evalScales[evalCount] = 0.5f * (wSumRest / resW1);
                    ++evalCount;
                }
            }
        }
        if (evalCount == 0u) return;
    } else {
        evalCount = min(gLightCount, 8u);
        [loop]
        for (uint li = 0u; li < evalCount; ++li) {
            evalIds[li] = li;
            evalScales[li] = 1.0f;
        }
    }

    float3 shadowOrig = pos + geomN * 2e-3f;

    [loop]
    for (uint ei = 0u; ei < evalCount; ++ei) {
        uint i = evalIds[ei];
        RtxLight lt = gLights[i];
        float lightPickScale = evalScales[ei];
        if (!useIndirectRis && !usePrimaryRis) {
            if (!isLightLinked(objId, i)) continue;
            if (!evalAllPrimary && lt.indirectScale <= 1e-5f) continue;
        }
        float dScale = ((lt.flags & 1u) != 0u) ? lt.diffScale : 0.0f;
        float sScale = ((lt.flags & 2u) != 0u) ? lt.specScale : 0.0f;
        if (dScale <= 1e-5f && sScale <= 1e-5f) continue;

        float3 L;
        float dist = 1e15f;
        float3 Li = lt.colorInt * (evalAllPrimary ? 1.0f : lt.indirectScale);
        float quadLightPdf = 0.0f;

        if (lt.type == 4u) {
            if (lt.decay.w > lt.decay.z + 1e-5f) {
                float3 dPosC = pos - lt.pos;
                float farBound = lt.decay.w + lt.radius;
                if (dot(dPosC, dPosC) >= farBound * farBound) continue;
            }
            uint nMl = (evalAllPrimary && (gLightCount <= 4u || i == bestPrimaryIdx)) ? 2u : 1u;
            float invNMl = 1.0f / float(nMl);
            float baseTriU = rand01(rng);
            bool hasTlasSurf = ((lt.flags & 64u) != 0u);
            bool diffHasMis = hasTlasSurf && canBounceDiff;
            bool specHasMis = hasTlasSurf && canBounceSpec;
            [loop]
            for (uint mk = 0u; mk < nMl; ++mk) {
                float2 xi2 = (useQmc && mk == 0u) ? frac(qmcAreaXi + float(i) * float2(0.381966f, 0.618034f)) : rand2(rng);
                float triU = frac(baseTriU + float(mk) * invNMl);
                float3 mlL;
                float mlDist;
                float3 mlLiFactor;
                float mlPdf;
                if (!sampleMeshLight(lt, pos, float3(xi2.x, xi2.y, triU), mlL, mlDist, mlLiFactor, mlPdf)) continue;
                float ndotl = dot(N, mlL);
                if (ndotl <= 0.0f) continue;
                float dec = evalLightDecay(lt.decay, mlDist);
                if (dec <= 1e-5f) continue;
                float3 mlLi = Li * mlLiFactor * dec;
                if (gLightBlockerCount != 0u && (lt.blockerMaskLo != 0u || lt.blockerMaskHi != 0u)) {
                    float blkA = evalLightBlockers(lt, pos, pos + mlL * mlDist);
                    if (blkA <= 1e-5f) continue;
                    mlLi *= blkA;
                }
                float3 specT, diffT;
                float bsdfPdf;
                evalBSDFSplit(em, N, V, mlL, specT, diffT, bsdfPdf);
                float3 fD = diffT * dScale;
                float3 fS = specT * sScale;
                if (luminance(fD + fS) <= 1e-7f) continue;
                float3 vis = float3(1.0f, 1.0f, 1.0f);
                if (!em.skipDirectShadow && (lt.flags & 8u) != 0u) {
                    vis = traceShadowTransmittanceRGB(shadowOrig, mlL, mlDist, inVolMesh, volMeshMatId);
                    vis = lerp(float3(1.0f, 1.0f, 1.0f), vis, saturate(lt.shadowDensity));
                }
                if (any(vis > 0.0f)) {
                    float wMisBase = misWeight(mlPdf / lightPickScale, bsdfPdf);
                    float wMisD = diffHasMis ? wMisBase : 1.0f;
                    float wMisS = specHasMis ? wMisBase : 1.0f;
                    float3 baseLi = mlLi * vis * (ndotl * lightPickScale * invNMl);
                    outDiff += fD * baseLi * wMisD;
                    outSpec += fS * baseLi * wMisS;
                }
            }
            continue;
        }

        if (lt.type == 0u) {
            float2 sunXi = frac(qmcAreaXi + float(i) * float2(0.381966f, 0.618034f));
            L = sampleDistantLight(lt, sunXi, useQmc, rng);
        } else if (lt.type == 1u || lt.type == 2u) {
            float3 toL = lt.pos - pos;
            float d2 = max(dot(toL, toL), 1e-4f);
            dist = sqrt(d2);
            if (lt.decay.w > lt.decay.z + 1e-5f && dist >= lt.decay.w) continue;
            L = toL / dist;
            Li *= 1.0f / max(d2, lt.radius * lt.radius + 1e-4f);
            if (lt.type == 2u) {
                float cosT = dot(-L, normalize(lt.dir));
                float cosOuter = lt.extra.x;
                float cosInner = lt.extra.y;
                if (cosT <= cosOuter) continue;
                float atten = (cosInner > cosOuter + 1e-5f) ? smoothstep(cosOuter, cosInner, cosT) : 1.0f;
                if (lt.extra.z > 1e-4f) atten *= pow(max(cosT, 0.0f), lt.extra.z);
                Li *= atten * evalSpotGobo(lt, -L);
            }
        } else {
            float3 lDir = normalize(lt.dir);
            float3 dPos = pos - lt.pos;
            float h = dot(dPos, lDir);
            if (h <= 1e-4f) continue;

            float dCenterSq = dot(dPos, dPos);
            if (lt.decay.w > lt.decay.z + 1e-5f) {
                float farBound = lt.decay.w + lt.extra.x + lt.extra.y;
                if (dCenterSq >= farBound * farBound) continue;
            }

            float spread = clamp(lt.extra.z, 0.005f, 1.0f);
            float invS = (1.0f / spread) - 1.0f;
            float spreadP = invS * invS;
            float spreadNorm = 0.5f * (spreadP + 2.0f);
            float area = max(lt.extra.w, 1e-4f);
            bool isNorm = ((lt.flags & 4u) != 0u);
            float2 xi = useQmc ? frac(qmcAreaXi + float(i) * float2(0.381966f, 0.618034f)) : rand2(rng);
            float su, sv;
            float3 sp;

            bool nearQuad = ((gSceneFlags & 2u) == 0u) && ((dCenterSq < 9.0f * area) || (h < 2.0f * max(lt.extra.x, lt.extra.y)));
            if (spreadP < 12.0f && nearQuad) {
                SphQuad sq = initSphQuad(pos, lt.pos, lt.axisU, lt.axisV, lt.extra.x, lt.extra.y);
                if (sq.S > 1e-4f) {
                    sp = sampleSphQuad(sq, xi, lt.extra.x, lt.extra.y, su, sv);
                    float3 toL = sp - pos;
                    float d2 = max(dot(toL, toL), 1e-6f);
                    dist = sqrt(d2);
                    L = toL / dist;
                    float cosL = dot(-L, lDir);
                    if (cosL <= 1e-5f) continue;
                    float spreadAtten = (spreadP > 1e-5f) ? (spreadNorm * pow(cosL, spreadP)) : 1.0f;
                    float qShape = evalQuadSoftShape(lt, su, sv);
                    if (qShape <= 1e-5f) continue;
                    Li *= evalQuadColorTex(lt, su, sv) * (qShape * spreadAtten * (isNorm ? (sq.S / area) : sq.S));
                    quadLightPdf = (1.0f / sq.S) / lightPickScale;
                } else {
                    su = (xi.x * 2.0f - 1.0f) * lt.extra.x;
                    sv = (xi.y * 2.0f - 1.0f) * lt.extra.y;
                    float qShape = evalQuadSoftShape(lt, su, sv);
                    if (qShape <= 1e-5f) continue;
                    sp = lt.pos + lt.axisU * su + lt.axisV * sv;
                    float3 toL = sp - pos;
                    float d2 = max(dot(toL, toL), 1e-4f);
                    dist = sqrt(d2);
                    L = toL / dist;
                    float cosL = dot(-L, lDir);
                    if (cosL <= 1e-5f) continue;
                    float spreadAtten = (spreadP > 1e-5f) ? (spreadNorm * pow(cosL, spreadP)) : 1.0f;
                    Li *= evalQuadColorTex(lt, su, sv) * (qShape * spreadAtten * (isNorm ? (cosL / d2) : (area * cosL / d2)));
                    quadLightPdf = (d2 / max(area * cosL, 1e-8f)) / lightPickScale;
                }
            } else if (spreadP < 12.0f) {
                su = (xi.x * 2.0f - 1.0f) * lt.extra.x;
                sv = (xi.y * 2.0f - 1.0f) * lt.extra.y;
                float qShape = evalQuadSoftShape(lt, su, sv);
                if (qShape <= 1e-5f) continue;
                sp = lt.pos + lt.axisU * su + lt.axisV * sv;
                float3 toL = sp - pos;
                float d2 = max(dot(toL, toL), 1e-4f);
                dist = sqrt(d2);
                L = toL / dist;
                float cosL = dot(-L, lDir);
                if (cosL <= 1e-5f) continue;
                float spreadAtten = (spreadP > 1e-5f) ? (spreadNorm * pow(cosL, spreadP)) : 1.0f;
                Li *= evalQuadColorTex(lt, su, sv) * (qShape * spreadAtten * (isNorm ? (cosL / d2) : (area * cosL / d2)));
                quadLightPdf = (d2 / max(area * cosL, 1e-8f)) / lightPickScale;
            } else {
                float minCos = clamp(exp(-9.21f / spreadP), 0.01f, 0.9999f);
                float tanHalf = sqrt(max(1.0f - minCos * minCos, 0.0f)) / minCos;
                float R = h * tanHalf;
                float pu = dot(dPos, lt.axisU);
                float pv = dot(dPos, lt.axisV);
                float uMin = max(-lt.extra.x, pu - R);
                float uMax = min(lt.extra.x, pu + R);
                float vMin = max(-lt.extra.y, pv - R);
                float vMax = min(lt.extra.y, pv + R);
                if (uMax <= uMin + 1e-6f || vMax <= vMin + 1e-6f) continue;
                float subArea = max((uMax - uMin) * (vMax - vMin), 1e-8f);
                su = lerp(uMin, uMax, xi.x);
                sv = lerp(vMin, vMax, xi.y);
                float qShape = evalQuadSoftShape(lt, su, sv);
                if (qShape <= 1e-5f) continue;
                sp = lt.pos + lt.axisU * su + lt.axisV * sv;
                float3 toL = sp - pos;
                float d2 = max(dot(toL, toL), 1e-4f);
                dist = sqrt(d2);
                L = toL / dist;
                float cosL = dot(-L, lDir);
                if (cosL <= max(minCos, 1e-5f)) continue;
                float spreadAtten = spreadNorm * pow(cosL, spreadP);
                Li *= evalQuadColorTex(lt, su, sv) * (qShape * spreadAtten * (subArea / area) * (isNorm ? (cosL / d2) : (area * cosL / d2)));
                quadLightPdf = (d2 / max(subArea * cosL, 1e-8f)) / lightPickScale;
            }
        }

        // Backfacing early-out BEFORE light blockers and BSDF!
        float ndotl = dot(N, L);
        if (ndotl <= 0.0f) continue;

        if (lt.type != 0u) {
            float dec = evalLightDecay(lt.decay, dist);
            if (dec <= 1e-5f) continue;
            Li *= dec;
        }
        if (gLightBlockerCount != 0u && (lt.blockerMaskLo != 0u || lt.blockerMaskHi != 0u)) {
            float3 lSamplePos = (lt.type == 0u) ? (pos + L * 1e5f) : (pos + L * dist);
            float blkA = evalLightBlockers(lt, pos, lSamplePos);
            if (blkA <= 1e-5f) continue;
            Li *= blkA;
        }

        float3 specT, diffT;
        float bsdfPdf;
        evalBSDFSplit(em, N, V, L, specT, diffT, bsdfPdf);
        float3 fD = diffT * dScale;
        float3 fS = specT * sScale;
        if (luminance(fD + fS) <= 1e-7f) continue;

        float3 vis = float3(1.0f, 1.0f, 1.0f);
        if (!em.skipDirectShadow && (lt.flags & 8u) != 0u) {
            vis = traceShadowTransmittanceRGB(shadowOrig, L, dist, inVolMesh, volMeshMatId);
            vis = lerp(float3(1.0f, 1.0f, 1.0f), vis, saturate(lt.shadowDensity));
        }
        if (any(vis > 0.0f)) {
            float wMis = (quadLightPdf > 0.0f) ? misWeight(quadLightPdf, bsdfPdf) : 1.0f;
            float3 wLi = Li * vis * (ndotl * lightPickScale * wMis);
            outDiff += fD * wLi;
            outSpec += fS * wLi;
        }
    }
}

// --- Direct Lighting at a Lambertian SSS Exit Point (Analytical Lights + SkyDome HDRI) ---
float3 evalSssExitDirect(float3 pos, float3 outGeomN, float3 outN, uint objId, bool inVolMesh, uint volMeshMatId, inout uint rng) {
    float3 accum = float3(0, 0, 0);
    float3 shadowOrig = pos + outGeomN * 2e-3f;

    if (gLightCount > 0u) {
        uint startIdx = 0u;
        uint endIdx = gLightCount;
        float lightPickScale = 1.0f;
        if (gLightCount > 4u) {
            float wSum = 0.0f;
            uint pickIdx = 0u;
            float pickW = 0.0f;
            [loop]
            for (uint li = 0u; li < gLightCount; ++li) {
                if (!isLightLinked(objId, li)) continue;
                float w = evalLightImportanceW(gLights[li], pos, outN, true);
                if (w <= 0.0f) continue;
                wSum += w;
                if (rand01(rng) * wSum < w) {
                    pickIdx = li;
                    pickW = w;
                }
            }
            if (wSum > 0.0f && pickW > 0.0f) {
                startIdx = pickIdx;
                endIdx = pickIdx + 1u;
                lightPickScale = wSum / pickW;
            } else {
                startIdx = gLightCount;
                endIdx = gLightCount;
            }
        }
        for (uint i = startIdx; i < endIdx; ++i) {
            if (!isLightLinked(objId, i)) continue;
            RtxLight lt = gLights[i];
            if ((lt.flags & 1u) == 0u || lt.diffScale <= 1e-5f) continue;
            float3 L;
            float dist = 1e15f;
            float3 Li = lt.colorInt * lt.diffScale;
            float quadLightPdf = 0.0f;
            if (lt.type == 0u) {
                L = sampleDistantLight(lt, float2(0,0), false, rng);
            } else if (lt.type == 1u || lt.type == 2u) {
                float3 toL = lt.pos - pos;
                float d2 = max(dot(toL, toL), 1e-4f);
                dist = sqrt(d2);
                L = toL / dist;
                Li *= 1.0f / max(d2, lt.radius * lt.radius + 1e-4f);
                if (lt.type == 2u) {
                    float cosT = dot(-L, normalize(lt.dir));
                    if (cosT <= lt.extra.x) continue;
                    float atten = (lt.extra.y > lt.extra.x + 1e-5f) ? smoothstep(lt.extra.x, lt.extra.y, cosT) : 1.0f;
                    if (lt.extra.z > 1e-4f) atten *= pow(max(cosT, 0.0f), lt.extra.z);
                    Li *= atten;
                }
            } else if (lt.type == 4u) {
                float3 mlLiF;
                float mlPdf;
                if (!sampleMeshLight(lt, pos, float3(rand2(rng), rand01(rng)), L, dist, mlLiF, mlPdf)) continue;
                Li *= mlLiF;
                quadLightPdf = ((lt.flags & 64u) != 0u) ? (mlPdf / lightPickScale) : 0.0f;
            } else {
                float2 xi = rand2(rng);
                float3 sp = lt.pos + lt.axisU * ((xi.x * 2.0f - 1.0f) * lt.extra.x) + lt.axisV * ((xi.y * 2.0f - 1.0f) * lt.extra.y);
                float3 toL = sp - pos;
                float d2 = max(dot(toL, toL), 1e-4f);
                dist = sqrt(d2);
                L = toL / dist;
                float cosL = dot(-L, normalize(lt.dir));
                if (cosL <= 1e-5f) continue;
                float spread = clamp(lt.extra.z, 0.005f, 1.0f);
                float invS = (1.0f / spread) - 1.0f;
                float spreadP = invS * invS;
                float spreadNorm = 0.5f * (spreadP + 2.0f);
                float spreadAtten = (spreadP > 1e-5f) ? (spreadNorm * pow(cosL, spreadP)) : 1.0f;
                float area = max(lt.extra.w, 1e-4f);
                bool isNorm = ((lt.flags & 4u) != 0u);
                Li *= spreadAtten * (isNorm ? (cosL / d2) : (area * cosL / d2));
                quadLightPdf = (d2 / max(area * cosL, 1e-8f)) / lightPickScale;
            }
            if (lt.type != 0u) {
                float dec = evalLightDecay(lt.decay, dist);
                if (dec <= 1e-5f) continue;
                Li *= dec;
            }
            float ndotl = dot(outN, L);
            if (ndotl <= 0.0f) continue;
            float3 vis = ((lt.flags & 8u) != 0u) ? lerp(float3(1, 1, 1), traceShadowTransmittanceRGB(shadowOrig, L, dist, inVolMesh, volMeshMatId), saturate(lt.shadowDensity)) : float3(1, 1, 1);
            if (any(vis > 0.0f)) {
                float bsdfPdf = ndotl * INV_PI;
                float wMis = (quadLightPdf > 0.0f) ? misWeight(quadLightPdf, bsdfPdf) : 1.0f;
                accum += Li * vis * (INV_PI * ndotl * lightPickScale * wMis);
            }
        }
    }

    if (gSkyIntensity > 0.0f && gSkyWidth > 0u && gSkyHeight > 0u && gSkyDiffScale > 1e-5f) {
        float3 skyRad;
        float skyPdf;
        float3 Lsky = sampleSkyDirection(rand2(rng), skyRad, skyPdf);
        float ndotl = dot(outN, Lsky);
        if (ndotl > 0.0f && skyPdf > 1e-7f) {
            float3 vis = traceShadowTransmittanceRGB(shadowOrig, Lsky, 1e15f, inVolMesh, volMeshMatId);
            if (any(vis > 0.0f)) {
                float bsdfPdf = ndotl * INV_PI;
                float w = misWeight(skyPdf, bsdfPdf);
                accum += skyRad * gSkyDiffScale * vis * (INV_PI * ndotl * w / skyPdf);
            }
        }
    }
    return accum;
}

// --- Direct Volume Scattering NEE inside Transmissive Media (Honey / Translucent Amber) ---
float3 evalVolumeDirectLights(float3 pos, float3 rayDir, float aniso, inout uint rng) {
    float3 accum = float3(0, 0, 0);
    if (gLightCount > 0u) {
        uint startIdx = 0u;
        uint endIdx = gLightCount;
        float lightPickScale = 1.0f;
        if (gLightCount > 4u) {
            float wSum = 0.0f;
            uint pickIdx = 0u;
            float pickW = 0.0f;
            [loop]
            for (uint li = 0u; li < gLightCount; ++li) {
                RtxLight cand = gLights[li];
                float bp = luminance(cand.colorInt);
                if (bp <= 1e-7f) continue;
                float w = bp;
                if (cand.type != 0u) {
                    float3 toC = cand.pos - pos;
                    float d2 = max(dot(toC, toC), 1e-3f);
                    float dist = sqrt(d2);
                    float3 lDir = toC / dist;
                    if (cand.type == 2u && dot(-lDir, normalize(cand.dir)) <= cand.extra.x) continue;
                    if (cand.type == 3u && dot(pos - cand.pos, normalize(cand.dir)) <= 1e-4f) continue;
                    float dec = evalLightDecay(cand.decay, dist);
                    if (dec <= 1e-5f) continue;
                    bool isNorm = ((cand.flags & 4u) != 0u);
                    float areaMul = ((cand.type == 3u || cand.type == 4u) && !isNorm) ? max(cand.extra.w, 1e-4f) : 1.0f;
                    w = bp * dec * areaMul / max(d2, cand.radius * cand.radius + 1e-2f);
                }
                if (w <= 0.0f) continue;
                wSum += w;
                if (rand01(rng) * wSum < w) {
                    pickIdx = li;
                    pickW = w;
                }
            }
            if (wSum > 0.0f && pickW > 0.0f) {
                startIdx = pickIdx;
                endIdx = pickIdx + 1u;
                lightPickScale = wSum / pickW;
            } else {
                startIdx = gLightCount;
                endIdx = gLightCount;
            }
        }
        for (uint i = startIdx; i < endIdx; ++i) {
            RtxLight lt = gLights[i];
            float3 L;
            float dist = 1e15f;
            float3 Li = lt.colorInt;
            if (lt.type == 0u) {
                L = sampleDistantLight(lt, float2(0,0), false, rng);
            } else if (lt.type == 1u || lt.type == 2u) {
                float3 toL = lt.pos - pos;
                float d2 = max(dot(toL, toL), 1e-4f);
                dist = sqrt(d2);
                L = toL / dist;
                Li *= 1.0f / max(d2, lt.radius * lt.radius + 1e-4f);
                if (lt.type == 2u) {
                    float cosT = dot(-L, normalize(lt.dir));
                    if (cosT <= lt.extra.x) continue;
                    float atten = (lt.extra.y > lt.extra.x + 1e-5f) ? smoothstep(lt.extra.x, lt.extra.y, cosT) : 1.0f;
                    if (lt.extra.z > 1e-4f) atten *= pow(max(cosT, 0.0f), lt.extra.z);
                    Li *= atten;
                }
            } else if (lt.type == 4u) {
                float3 mlLiF;
                float mlPdf;
                if (!sampleMeshLight(lt, pos, float3(rand2(rng), rand01(rng)), L, dist, mlLiF, mlPdf)) continue;
                Li *= mlLiF;
            } else {
                float2 xi = rand2(rng);
                float3 sp = lt.pos + lt.axisU * ((xi.x * 2.0f - 1.0f) * lt.extra.x) + lt.axisV * ((xi.y * 2.0f - 1.0f) * lt.extra.y);
                float3 toL = sp - pos;
                float d2 = max(dot(toL, toL), 1e-4f);
                dist = sqrt(d2);
                L = toL / dist;
                float cosL = dot(-L, normalize(lt.dir));
                if (cosL <= 1e-5f) continue;
                float area = max(lt.extra.w, 1e-4f);
                bool isNorm = ((lt.flags & 4u) != 0u);
                Li *= (isNorm ? (cosL / d2) : (area * cosL / d2));
            }
            float phase = evalHenyeyGreenstein(dot(rayDir, L), aniso);
            float3 vis = ((lt.flags & 8u) != 0u) ? traceShadowTransmittanceRGB(pos, L, dist) : float3(1, 1, 1);
            if (any(vis > 0.0f)) {
                accum += Li * vis * (phase * lightPickScale);
            }
        }
    }
    if (gSkyIntensity > 0.0f && gSkyWidth > 0u && gSkyHeight > 0u) {
        float3 skyRad;
        float skyPdf;
        float3 Lsky = sampleSkyDirection(rand2(rng), skyRad, skyPdf);
        if (skyPdf > 1e-7f) {
            float phase = evalHenyeyGreenstein(dot(rayDir, Lsky), aniso);
            float3 vis = traceShadowTransmittanceRGB(pos, Lsky, 1e15f);
            if (any(vis > 0.0f)) {
                accum += skyRad * vis * (phase / skyPdf);
            }
        }
    }
    return accum;
}

// --- Real-Time Arnold aiStandardVolume Mesh Volumes (Homogeneous & 3D Procedural aiNoise Density) ---
bool probeVolMeshCastsShadow(float3 origin, float3 dir, float tMax) {
    RayDesc ray;
    ray.Origin = origin;
    ray.Direction = dir;
    ray.TMin = 1e-4f;
    ray.TMax = max(tMax, 2e-4f);
    RayQuery<RAY_FLAG_FORCE_NON_OPAQUE | RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> q;
    q.TraceRayInline(gScene, RAY_FLAG_FORCE_NON_OPAQUE, 0x02u, ray);
    while (q.Proceed()) {
        if (q.CandidateType() == CANDIDATE_NON_OPAQUE_TRIANGLE) {
            uint triIdx = gInstanceFirstTri[q.CandidateInstanceID()] + q.CandidatePrimitiveIndex();
            uint contrib = q.CandidateInstanceContributionToHitGroupIndex();
            uint matId = (contrib > 0u) ? (contrib - 1u) : (gTriMat[triIdx] & 0xFFFFu);
            if ((gMaterials[matId].flags & 128u) != 0u) {
                q.CommitNonOpaqueTriangleHit();
                q.Abort();
                return true;
            }
        }
    }
    return false;
}

bool detectInitialMeshVolume(float3 origin, out uint outVolMatId) {
    outVolMatId = 0u;
    RayDesc ray;
    ray.Origin = origin;
    ray.Direction = float3(0.0f, 1.0f, 0.0f);
    ray.TMin = 1e-4f;
    ray.TMax = 1e6f;
    RayQuery<RAY_FLAG_FORCE_NON_OPAQUE | RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> q;
    q.TraceRayInline(gScene, RAY_FLAG_FORCE_NON_OPAQUE, 0x01u, ray);
    while (q.Proceed()) {
        if (q.CandidateType() == CANDIDATE_NON_OPAQUE_TRIANGLE) {
            uint triIdx = gInstanceFirstTri[q.CandidateInstanceID()] + q.CandidatePrimitiveIndex();
            uint contrib = q.CandidateInstanceContributionToHitGroupIndex();
            uint matId = (contrib > 0u) ? (contrib - 1u) : (gTriMat[triIdx] & 0xFFFFu);
            if ((gMaterials[matId].flags & 128u) != 0u) {
                q.CommitNonOpaqueTriangleHit();
            }
        }
    }
    if (q.CommittedStatus() != COMMITTED_TRIANGLE_HIT) return false;
    uint triIdx = gInstanceFirstTri[q.CommittedInstanceID()] + q.CommittedPrimitiveIndex();
    uint contrib = q.CommittedInstanceContributionToHitGroupIndex();
    uint matId = (contrib > 0u) ? (contrib - 1u) : (gTriMat[triIdx] & 0xFFFFu);
    uint i0 = gIndices[triIdx * 3u + 0u];
    uint i1 = gIndices[triIdx * 3u + 1u];
    uint i2 = gIndices[triIdx * 3u + 2u];
    float3x4 o2w = q.CommittedObjectToWorld3x4();
    float3 p0 = mul(o2w, float4(readSceneVertex(i0).pos, 1.0f));
    float3 p1 = mul(o2w, float4(readSceneVertex(i1).pos, 1.0f));
    float3 p2 = mul(o2w, float4(readSceneVertex(i2).pos, 1.0f));
    float3 gN = cross(p1 - p0, p2 - p0);
    // Upward ray hitting the INSIDE (back face) of the nearest volume boundary means camera is inside it!
    if (dot(gN, float3(0.0f, 1.0f, 0.0f)) > 0.0f) {
        float3 hitP = origin + float3(0.0f, q.CommittedRayT(), 0.0f);
        bool castsShd = probeVolMeshCastsShadow(hitP - float3(0.0f, 0.1f, 0.0f), float3(0.0f, 1.0f, 0.0f), 0.2f);
        outVolMatId = matId | (castsShd ? 0x80000000u : 0u);
        return true;
    }
    return false;
}

float3 evalMeshVolumeDirectLights(float3 pos, float3 rayDir, float aniso, uint volMatId, inout uint rng) {
    float3 accum = float3(0, 0, 0);
    if (gLightCount > 0u) {
        uint startIdx = 0u;
        uint endIdx = gLightCount;
        float lightPickScale = 1.0f;
        if (gLightCount > 4u) {
            float wSum = 0.0f;
            uint pickIdx = 0u;
            float pickW = 0.0f;
            [loop]
            for (uint li = 0u; li < gLightCount; ++li) {
                RtxLight cand = gLights[li];
                if (cand.volumeScale <= 1e-5f) continue;
                float bp = luminance(cand.colorInt) * cand.volumeScale;
                if (bp <= 1e-7f) continue;
                float w = bp;
                if (cand.type != 0u) {
                    float3 toC = cand.pos - pos;
                    float d2 = max(dot(toC, toC), 1e-3f);
                    float dist = sqrt(d2);
                    float3 lDir = toC / dist;
                    if (cand.type == 2u && dot(-lDir, normalize(cand.dir)) <= cand.extra.x) continue;
                    if (cand.type == 3u && dot(pos - cand.pos, normalize(cand.dir)) <= 1e-4f) continue;
                    float dec = evalLightDecay(cand.decay, dist);
                    if (dec <= 1e-5f) continue;
                    bool isNorm = ((cand.flags & 4u) != 0u);
                    float areaMul = ((cand.type == 3u || cand.type == 4u) && !isNorm) ? max(cand.extra.w, 1e-4f) : 1.0f;
                    w = bp * dec * areaMul / max(d2, cand.radius * cand.radius + 1e-2f);
                }
                if (w <= 0.0f) continue;
                wSum += w;
                if (rand01(rng) * wSum < w) {
                    pickIdx = li;
                    pickW = w;
                }
            }
            if (wSum > 0.0f && pickW > 0.0f) {
                startIdx = pickIdx;
                endIdx = pickIdx + 1u;
                lightPickScale = wSum / pickW;
            } else {
                startIdx = gLightCount;
                endIdx = gLightCount;
            }
        }
        for (uint i = startIdx; i < endIdx; ++i) {
            RtxLight lt = gLights[i];
            if (lt.volumeScale <= 1e-5f) continue;
            float3 L;
            float dist = 1e15f;
            float3 Li = lt.colorInt * lt.volumeScale;
            if (lt.type == 0u) {
                L = sampleDistantLight(lt, float2(0,0), false, rng);
            } else if (lt.type == 1u || lt.type == 2u) {
                float3 toL = lt.pos - pos;
                float d2 = max(dot(toL, toL), 1e-4f);
                dist = sqrt(d2);
                L = toL / dist;
                float dec = evalLightDecay(lt.decay, dist);
                if (dec <= 1e-5f) continue;
                Li *= dec / max(d2, lt.radius * lt.radius + 1e-4f);
                if (lt.type == 2u) {
                    float cosT = dot(-L, normalize(lt.dir));
                    if (cosT <= lt.extra.x) continue;
                    float atten = (lt.extra.y > lt.extra.x + 1e-5f) ? smoothstep(lt.extra.x, lt.extra.y, cosT) : 1.0f;
                    if (lt.extra.z > 1e-4f) atten *= pow(max(cosT, 0.0f), lt.extra.z);
                    Li *= atten * evalSpotGobo(lt, -L);
                }
            } else if (lt.type == 4u) {
                float3 mlLiF;
                float mlPdf;
                if (!sampleMeshLight(lt, pos, float3(rand2(rng), rand01(rng)), L, dist, mlLiF, mlPdf)) continue;
                float dec = evalLightDecay(lt.decay, dist);
                if (dec <= 1e-5f) continue;
                Li *= mlLiF * dec;
            } else {
                float2 xi = rand2(rng);
                float3 sp = lt.pos + lt.axisU * ((xi.x * 2.0f - 1.0f) * lt.extra.x) + lt.axisV * ((xi.y * 2.0f - 1.0f) * lt.extra.y);
                float3 toL = sp - pos;
                float d2 = max(dot(toL, toL), 1e-4f);
                dist = sqrt(d2);
                L = toL / dist;
                float cosL = dot(-L, normalize(lt.dir));
                if (cosL <= 1e-5f) continue;
                float dec = evalLightDecay(lt.decay, dist);
                if (dec <= 1e-5f) continue;
                float spread = clamp(lt.extra.z, 0.005f, 1.0f);
                float invS = (1.0f / spread) - 1.0f;
                float spreadP = invS * invS;
                float spreadNorm = 0.5f * (spreadP + 2.0f);
                float spreadAtten = (spreadP > 1e-5f) ? (spreadNorm * pow(cosL, spreadP)) : 1.0f;
                float area = max(lt.extra.w, 1e-4f);
                bool isNorm = ((lt.flags & 4u) != 0u);
                Li *= (isNorm ? (cosL / d2) : (area * cosL / d2)) * dec * spreadAtten;
            }
            float blk = evalLightBlockers(lt, pos, pos + L * min(dist, 1e6f));
            if (blk <= 1e-5f) continue;
            Li *= blk;
            float phase = evalHenyeyGreenstein(dot(rayDir, L), aniso);
            bool castVolShd = ((lt.flags & 16u) != 0u);
            float3 vis = castVolShd ? lerp(float3(1.0f, 1.0f, 1.0f), traceShadowTransmittanceRGB(pos, L, dist, true, volMatId), saturate(lt.shadowDensity)) : float3(1.0f, 1.0f, 1.0f);
            if (any(vis > 0.0f)) {
                accum += Li * vis * (phase * lightPickScale);
            }
        }
    }
    if (gSkyIntensity > 0.0f && gSkyVolumeScale > 1e-5f) {
        if (gSkyWidth > 0u && gSkyHeight > 0u) {
            float3 skyRad;
            float skyPdf;
            float3 Lsky = sampleSkyDirection(rand2(rng), skyRad, skyPdf);
            if (skyPdf > 1e-7f) {
                float phase = evalHenyeyGreenstein(dot(rayDir, Lsky), aniso);
                bool skyShd = ((gSkyCameraVis & 2u) != 0u);
                float3 vis = skyShd ? traceShadowTransmittanceRGB(pos, Lsky, 1e15f, true, volMatId) : float3(1.0f, 1.0f, 1.0f);
                if (any(vis > 0.0f)) {
                    accum += skyRad * gSkyVolumeScale * vis * (phase / skyPdf);
                }
            }
        } else {
            // Solid-color SkyDome ambient illumination for volume clouds/fog (exact Arnold aiSkyDomeLight.aiVolume parity)
            float2 u = rand2(rng);
            float z = 1.0f - 2.0f * u.x;
            float r = sqrt(max(1.0f - z * z, 0.0f));
            float phi = TWO_PI * u.y;
            float3 Lsky = float3(r * cos(phi), z, r * sin(phi));
            bool skyShd = ((gSkyCameraVis & 2u) != 0u);
            float3 vis = skyShd ? traceShadowTransmittanceRGB(pos, Lsky, 1e15f, true, volMatId) : float3(1.0f, 1.0f, 1.0f);
            accum += (gSkyColorTint * gSkyIntensity * gSkyVolumeScale) * vis;
        }
    }
    return accum;
}

void integrateMeshVolumeSegment(
    float3 segOrig, float3 rayDir, float segLen, RtxMaterial vm, uint volMatId, uint bounce, float qmcVolU,
    inout uint rng, inout float3 throughput, inout float3 radOut, inout float hitAlpha, inout float sampleAlpha
) {
    float baseD = max(vm.baseWeight, 0.0f);
    if (baseD <= 1e-7f || segLen <= 1e-4f) return;
    float clampedLen = min(segLen, 200000.0f);
    bool hasNoise = (vm.transProjLayer >= 0);
    bool fastMode = ((gSceneFlags & 2u) != 0u);
    uint steps = hasNoise ? (fastMode ? 6u : 12u) : (fastMode ? 6u : 8u);
    if (bounce > 0u) steps = min(steps, 2u);
    float stepLen = clampedLen / float(steps);
    float3 transCol = clamp(vm.transColor, float3(1e-4f, 1e-4f, 1e-4f), float3(1.0f, 1.0f, 1.0f));
    float3 unitSigT = -log(transCol) / max(vm.transDepth, 1e-4f);
    float3 unitSigS = max(vm.baseColor * vm.specWeight, float3(0.0f, 0.0f, 0.0f));
    unitSigT = max(unitSigT, unitSigS);
    float3 unitEmit = max(vm.emissionColor * vm.emissionWeight, float3(0.0f, 0.0f, 0.0f));
    float aniso = clamp(vm.transScatterAniso, -0.95f, 0.95f);

    float3 curTr = float3(1.0f, 1.0f, 1.0f);
    float3 inScatter = float3(0.0f, 0.0f, 0.0f);

    [loop]
    for (uint k = 0u; k < steps; ++k) {
        float uStep = (bounce == 0u) ? frac(qmcVolU + float(k) * 0.61803399f) : rand01(rng);
        float t = stepLen * (float(k) + uStep);
        float3 p = segOrig + rayDir * t;
        float d = baseD;
        if (hasNoise) {
            float pVal;
            evalWorldProjLayer(gProjLayers[vm.transProjLayer], p, float3(0.0f, 1.0f, 0.0f), true, float2(0.5f, 0.5f), 1.0f, rng, pVal);
            d *= saturate(pVal);
        }
        if (d <= 1e-6f) continue;

        float3 sigT = unitSigT * d;
        float3 sigS = unitSigS * d;
        float3 emV = unitEmit * d;
        float3 stepTr = exp(-sigT * stepLen);
        float3 wInt = float3(
            (sigT.r > 1e-5f) ? ((1.0f - stepTr.r) / sigT.r) : stepLen,
            (sigT.g > 1e-5f) ? ((1.0f - stepTr.g) / sigT.g) : stepLen,
            (sigT.b > 1e-5f) ? ((1.0f - stepTr.b) / sigT.b) : stepLen
        );
        float3 directL = any(sigS > 1e-7f) ? evalMeshVolumeDirectLights(p, rayDir, aniso, volMatId, rng) : float3(0.0f, 0.0f, 0.0f);
        float3 stepRad = (sigS * directL + emV) * wInt;
        float pk = max(stepRad.r, max(stepRad.g, stepRad.b));
        if (pk > 20.0f) stepRad *= (20.0f / pk);
        inScatter += curTr * stepRad;
        curTr *= stepTr;
        if (max(curTr.r, max(curTr.g, curTr.b)) < 0.005f) break;
    }

    radOut += throughput * inScatter;
    throughput *= curTr;
    if (bounce == 0u) {
        float volAlpha = saturate(1.0f - luminance(curTr));
        if (volAlpha > 0.005f) {
            hitAlpha = max(hitAlpha, volAlpha);
            sampleAlpha = max(sampleAlpha, volAlpha);
        }
    }
}

// --- Real-Time Atmospheric Volumetric Fog (Equi-Angular Spot/Point/Area + Stratified Dir + Analytic aiFog) ---
bool clipRaySphereInterval(float3 ro, float3 rd, float3 center, float radius, inout float tMin, inout float tMax) {
    float3 oc = ro - center;
    float b = dot(oc, rd);
    float c = dot(oc, oc) - radius * radius;
    float disc = b * b - c;
    if (disc <= 0.0f) return false;
    float s = sqrt(disc);
    tMin = max(tMin, -b - s);
    tMax = min(tMax, -b + s);
    return tMax > tMin + 1e-4f;
}

bool clipRayHalfSpace(float3 ro, float3 rd, float3 planePt, float3 planeN, inout float tMin, inout float tMax) {
    float dn = dot(rd, planeN);
    float vn = dot(ro - planePt, planeN);
    if (dn > 1e-6f) {
        tMin = max(tMin, -vn / dn);
    } else if (dn < -1e-6f) {
        tMax = min(tMax, -vn / dn);
    } else if (vn < 0.0f) {
        return false;
    }
    return tMax > tMin + 1e-4f;
}

// Analytic camera-ray intersection with spotlight outer cone (eliminates wasted samples outside the beam!)
bool clipRaySpotCone(float3 ro, float3 rd, float3 apex, float3 axis, float cosOuter, inout float tMin, inout float tMax) {
    if (!clipRayHalfSpace(ro, rd, apex, axis, tMin, tMax)) return false;
    if (cosOuter <= 1e-4f) return true; // >= 90 deg half-angle: forward half-space only
    float3 v = ro - apex;
    float da = dot(rd, axis);
    float va = dot(v, axis);
    float c2 = cosOuter * cosOuter;
    float q2 = da * da - c2;
    float q1 = da * va - c2 * dot(rd, v);
    float q0 = va * va - c2 * dot(v, v);
    if (q2 < -1e-6f) {
        float disc = q1 * q1 - q2 * q0;
        if (disc <= 0.0f) return false;
        float s = sqrt(disc);
        float r1 = (-q1 + s) / q2; // smaller root (q2 < 0)
        float r2 = (-q1 - s) / q2; // larger root
        tMin = max(tMin, r1);
        tMax = min(tMax, r2);
        return tMax > tMin + 1e-4f;
    } else if (q2 > 1e-6f) {
        float disc = q1 * q1 - q2 * q0;
        if (disc <= 0.0f) return true; // entire forward ray is inside cone
        float s = sqrt(disc);
        float r1 = (-q1 - s) / q2;
        float r2 = (-q1 + s) / q2;
        // Valid region is (-inf, r1] U [r2, +inf) intersected with forward-clipped [tMin, tMax]
        float a0 = tMin, a1 = min(tMax, r1);
        float b0 = max(tMin, r2), b1 = tMax;
        bool hasA = (a1 > a0 + 1e-4f);
        bool hasB = (b1 > b0 + 1e-4f);
        if (hasA && !hasB) { tMin = a0; tMax = a1; return true; }
        if (hasB && !hasA) { tMin = b0; tMax = b1; return true; }
        if (hasA && hasB) {
            // Keep whichever segment lies inside the forward cone (check midpoint)
            float tmA = 0.5f * (a0 + a1);
            float3 pA = (ro + rd * tmA) - apex;
            if (dot(pA, axis) >= cosOuter * length(pA) - 1e-4f) { tMin = a0; tMax = a1; return true; }
            tMin = b0; tMax = b1; return true;
        }
        return false;
    } else {
        // Linear: 2*q1*t + q0 >= 0
        if (q1 > 1e-6f) tMin = max(tMin, -q0 / (2.0f * q1));
        else if (q1 < -1e-6f) tMax = min(tMax, -q0 / (2.0f * q1));
        else if (q0 < 0.0f) return false;
        return tMax > tMin + 1e-4f;
    }
}

float4 evalAtmosphericVolume(float3 camPos, float3 rayDir, float tGeom, bool hasGeomHit, float qmcVolU, float qmcVolPickU, inout uint rng) {
    float maxD = max(gVolFogMaxDist, 1.0f);
    // Mode 1 (aiAtmosphereVolume): unbounded (1e6) on sky rays so distant spotlights/cones outside
    // geometry never clip in mid-air (100% Arnold parity!); Mode 2 (aiFog): bounded by maxD on sky rays.
    float tEnd = hasGeomHit ? max(tGeom, 0.0f) : ((gVolFogMode == 1u) ? 1e6f : maxD);
    if (tEnd <= 1e-4f || gVolFogMode == 0u) return float4(0.0f, 0.0f, 0.0f, 1.0f);

    // Mode 2: Arnold aiFog (analytic exponential height / distance fog -> zero noise!)
    if (gVolFogMode == 2u) {
        float dens = max(gVolFogDensity, 0.0f);
        if (dens <= 1e-7f) return float4(0.0f, 0.0f, 0.0f, 1.0f);
        float opticalDepth = 0.0f;
        if (gVolFogHeight > 1e-4f) {
            float3 gN = gVolFogGroundN;
            float h0 = dot(camPos - gVolFogGroundPt, gN);
            float dh = dot(rayDir, gN);
            float h1 = h0 + dh * tEnd;
            float invH = 1.0f / gVolFogHeight;
            if (abs(dh) < 1e-5f) {
                opticalDepth = dens * tEnd * exp(-max(h0, 0.0f) * invH);
            } else {
                // Split at ground plane h = 0 if ray crosses it
                float tZero = -h0 / dh;
                if (tZero > 0.0f && tZero < tEnd) {
                    if (h0 <= 0.0f) {
                        // [0, tZero] below ground (full density), [tZero, tEnd] above ground (exp decay)
                        opticalDepth = dens * tZero + dens * (1.0f - exp(-max(h1, 0.0f) * invH)) / (dh * invH);
                    } else {
                        // [0, tZero] above ground, [tZero, tEnd] below ground
                        opticalDepth = dens * (1.0f - exp(-max(h0, 0.0f) * invH)) / (-dh * invH) + dens * (tEnd - tZero);
                    }
                } else if (h0 <= 0.0f && h1 <= 0.0f) {
                    opticalDepth = dens * tEnd;
                } else {
                    float e0 = exp(-max(h0, 0.0f) * invH);
                    float e1 = exp(-max(h1, 0.0f) * invH);
                    opticalDepth = dens * (e0 - e1) / (dh * invH);
                }
            }
        } else {
            opticalDepth = dens * tEnd;
        }
        float tr = exp(-max(opticalDepth, 0.0f));
        float3 inscat = max(gVolFogColor, float3(0.0f, 0.0f, 0.0f)) * (1.0f - tr);
        return float4(inscat, tr);
    }

    // Mode 1: Arnold aiAtmosphereVolume / ReaPencil Volumetric Light Shafts
    float affectCam = saturate(gVolFogAffectCam);
    if (affectCam <= 1e-5f) return float4(0.0f, 0.0f, 0.0f, 1.0f);

    float3 sigmaS = max(gVolFogDensity, 0.0f) * max(gVolFogColor, float3(0.0f, 0.0f, 0.0f));
    float3 sigmaT = max(gVolFogAtten, 0.0f) * max(gVolFogAttenColor, float3(0.0f, 0.0f, 0.0f));
    float sigmaTLum = max(luminance(sigmaT), 0.0f);
    float3 trEndRgb = exp(-sigmaT * tEnd);
    float trEndScalar = lerp(1.0f, saturate(luminance(trEndRgb)), affectCam);

    if (!any(sigmaS > 1e-7f)) {
        return float4(0.0f, 0.0f, 0.0f, trEndScalar);
    }

    float g = clamp(gVolFogAniso, -0.95f, 0.95f);
    uint nVol = clamp(gVolFogSamples, 1u, 16u);
    if ((gSceneFlags & 2u) != 0u) {
        nVol = min(nVol, 2u);
    } else if (gSppThisFrame > 1u) {
        // Total volumetric samples/frame = gSppThisFrame * nVol -> distribute across spp cleanly
        nVol = max(1u, (nVol + gSppThisFrame / 2u) / gSppThisFrame);
    }
    float invN = 1.0f / float(nVol);
    float3 accumIn = float3(0.0f, 0.0f, 0.0f);

    // Ray-clipped importance-weighted volumetric light selection:
    //   1) Clip [t0, t1] against decay sphere / spot cone / quad half-space FIRST so out-of-cone lights get weight 0!
    //   2) If <= 2 intersecting lights: evaluate ALL deterministically (zero light-selection variance!).
    //   3) If > 2 intersecting lights: Top-1 deterministic (zero variance on dominant beam!) + 1 weighted RIS over the rest!
    if (gLightCount > 0u) {
        uint intersectCount = 0u;
        uint topIdx0 = 0xFFFFFFFFu;
        uint topIdx1 = 0xFFFFFFFFu;
        float topW0 = 0.0f;
        float topW1 = 0.0f;
        float totalW = 0.0f;
        [loop]
        for (uint vi = 0u; vi < gLightCount; ++vi) {
            RtxLight vlt = gLights[vi];
            if (vlt.volumeScale <= 1e-5f || vlt.type == 0u) continue;
            float vt0 = 0.0f;
            float vt1 = tEnd;
            if (vlt.decay.w > vlt.decay.z + 1e-4f) {
                float clipR = vlt.decay.w + ((vlt.type == 4u) ? vlt.radius : 0.0f);
                if (!clipRaySphereInterval(camPos, rayDir, vlt.pos, clipR, vt0, vt1)) continue;
            }
            if (vlt.type == 2u) {
                if (!clipRaySpotCone(camPos, rayDir, vlt.pos, normalize(vlt.dir), vlt.extra.x, vt0, vt1)) continue;
            } else if (vlt.type == 3u) {
                if (!clipRayHalfSpace(camPos, rayDir, vlt.pos, normalize(vlt.dir), vt0, vt1)) continue;
            }
            if (vt1 <= vt0 + 1e-4f) continue;

            float vDelta = dot(vlt.pos - camPos, rayDir);
            float vDperp = max(length((camPos + rayDir * vDelta) - vlt.pos), 1e-2f);
            float vDtheta = abs(atan2(vt1 - vDelta, vDperp) - atan2(vt0 - vDelta, vDperp));
            if (vDtheta < 1e-6f) continue;
            bool vIsNorm = ((vlt.flags & 4u) != 0u);
            float vAreaMul = ((vlt.type == 3u || vlt.type == 4u) && !vIsNorm) ? max(vlt.extra.w, 1e-4f) : 1.0f;
            float vMidT = clamp(vDelta, vt0, vt1);
            float vTrMid = exp(-sigmaTLum * (vMidT + vDperp));
            float w = max(luminance(vlt.colorInt) * vlt.volumeScale * vAreaMul * (vDtheta / vDperp) * vTrMid, 1e-7f);
            ++intersectCount;
            totalW += w;
            if (w > topW0) {
                topW1 = topW0; topIdx1 = topIdx0;
                topW0 = w;     topIdx0 = vi;
            } else if (w > topW1) {
                topW1 = w;     topIdx1 = vi;
            }
        }

        uint evalVolIds[2];
        float evalVolScales[2];
        uint evalVolCount = 0u;
        if (intersectCount == 1u && topIdx0 != 0xFFFFFFFFu) {
            evalVolIds[0] = topIdx0;
            evalVolScales[0] = 1.0f;
            evalVolCount = 1u;
        } else if (intersectCount == 2u && topIdx0 != 0xFFFFFFFFu && topIdx1 != 0xFFFFFFFFu) {
            evalVolIds[0] = topIdx0; evalVolScales[0] = 1.0f;
            evalVolIds[1] = topIdx1; evalVolScales[1] = 1.0f;
            evalVolCount = 2u;
        } else if (intersectCount > 2u && topIdx0 != 0xFFFFFFFFu) {
            evalVolIds[0] = topIdx0;
            evalVolScales[0] = 1.0f;
            evalVolCount = 1u;
            float wRestSum = max(totalW - topW0, 0.0f);
            if (wRestSum > 1e-8f) {
                float uPick = qmcVolPickU * wRestSum;
                float runW = 0.0f;
                uint pickIdx = 0xFFFFFFFFu;
                float pickW = 0.0f;
                [loop]
                for (uint vi = 0u; vi < gLightCount; ++vi) {
                    if (vi == topIdx0) continue;
                    RtxLight vlt = gLights[vi];
                    if (vlt.volumeScale <= 1e-5f || vlt.type == 0u) continue;
                    float vt0 = 0.0f;
                    float vt1 = tEnd;
                    if (vlt.decay.w > vlt.decay.z + 1e-4f) {
                        float clipR = vlt.decay.w + ((vlt.type == 4u) ? vlt.radius : 0.0f);
                        if (!clipRaySphereInterval(camPos, rayDir, vlt.pos, clipR, vt0, vt1)) continue;
                    }
                    if (vlt.type == 2u) {
                        if (!clipRaySpotCone(camPos, rayDir, vlt.pos, normalize(vlt.dir), vlt.extra.x, vt0, vt1)) continue;
                    } else if (vlt.type == 3u) {
                        if (!clipRayHalfSpace(camPos, rayDir, vlt.pos, normalize(vlt.dir), vt0, vt1)) continue;
                    }
                    if (vt1 <= vt0 + 1e-4f) continue;
                    float vDelta = dot(vlt.pos - camPos, rayDir);
                    float vDperp = max(length((camPos + rayDir * vDelta) - vlt.pos), 1e-2f);
                    float vDtheta = abs(atan2(vt1 - vDelta, vDperp) - atan2(vt0 - vDelta, vDperp));
                    if (vDtheta < 1e-6f) continue;
                    bool vIsNorm = ((vlt.flags & 4u) != 0u);
                    float vAreaMul = ((vlt.type == 3u || vlt.type == 4u) && !vIsNorm) ? max(vlt.extra.w, 1e-4f) : 1.0f;
                    float vMidT = clamp(vDelta, vt0, vt1);
                    float vTrMid = exp(-sigmaTLum * (vMidT + vDperp));
                    float w = max(luminance(vlt.colorInt) * vlt.volumeScale * vAreaMul * (vDtheta / vDperp) * vTrMid, 1e-7f);
                    pickIdx = vi;
                    pickW = w;
                    runW += w;
                    if (runW >= uPick) break;
                }
                if (pickIdx != 0xFFFFFFFFu && pickW > 1e-8f) {
                    evalVolIds[1] = pickIdx;
                    evalVolScales[1] = wRestSum / pickW;
                    evalVolCount = 2u;
                }
            }
        }

        for (uint ei = 0u; ei < evalVolCount; ++ei) {
            uint i = evalVolIds[ei];
            float lightPickScale = evalVolScales[ei];
            RtxLight lt = gLights[i];
            bool castVolShd = ((lt.flags & 16u) != 0u);

            // Local light (1=Point, 2=Spot, 3=Quad Area, 4=Mesh Light): tighten [t0, t1] + Equi-Angular sampling (cancels 1/r^2!)
            {
                float t0 = 0.0f;
                float t1 = tEnd;
                if (lt.decay.w > lt.decay.z + 1e-4f) {
                    float clipR = lt.decay.w + ((lt.type == 4u) ? lt.radius : 0.0f);
                    if (!clipRaySphereInterval(camPos, rayDir, lt.pos, clipR, t0, t1)) continue;
                }
                if (lt.type == 2u) {
                    if (!clipRaySpotCone(camPos, rayDir, lt.pos, normalize(lt.dir), lt.extra.x, t0, t1)) continue;
                } else if (lt.type == 3u) {
                    if (!clipRayHalfSpace(camPos, rayDir, lt.pos, normalize(lt.dir), t0, t1)) continue;
                }
                if (t1 <= t0 + 1e-4f) continue;

                float delta = dot(lt.pos - camPos, rayDir);
                float3 closestPt = camPos + rayDir * delta;
                float Dperp = max(length(closestPt - lt.pos), 1e-2f);
                float thetaA = atan2(t0 - delta, Dperp);
                float thetaB = atan2(t1 - delta, Dperp);
                float dTheta = thetaB - thetaA;
                if (abs(dTheta) < 1e-6f) continue;

                float3 locSum = float3(0.0f, 0.0f, 0.0f);
                for (uint k = 0u; k < nVol; ++k) {
                    float u = (float(k) + frac(qmcVolU + float(ei) * 0.61803399f)) * invN;
                    float theta = lerp(thetaA, thetaB, u);
                    float tanT = tan(theta);
                    float t = clamp(delta + Dperp * tanT, t0, t1);
                    float dt = t - delta;
                    float pdfT = Dperp / max(dTheta * (Dperp * Dperp + dt * dt), 1e-8f);
                    float3 pos = camPos + rayDir * t;

                    float3 L;
                    float dist;
                    float3 Li = lt.colorInt * lt.volumeScale;
                    if (lt.type == 1u || lt.type == 2u) {
                        float3 toL = lt.pos - pos;
                        float d2 = max(dot(toL, toL), 1e-4f);
                        dist = sqrt(d2);
                        L = toL / dist;
                        float dec = evalLightDecay(lt.decay, dist);
                        if (dec <= 1e-5f) continue;
                        Li *= dec / max(d2, lt.radius * lt.radius + 1e-4f);
                        if (lt.type == 2u) {
                            float cosT = dot(-L, normalize(lt.dir));
                            if (cosT <= lt.extra.x) continue;
                            float atten = (lt.extra.y > lt.extra.x + 1e-5f) ? smoothstep(lt.extra.x, lt.extra.y, cosT) : 1.0f;
                            if (lt.extra.z > 1e-4f) atten *= pow(max(cosT, 0.0f), lt.extra.z);
                            Li *= atten * evalSpotGobo(lt, -L);
                        }
                    } else if (lt.type == 4u) {
                        float3 mlLiF;
                        float mlPdf;
                        if (!sampleMeshLight(lt, pos, float3(rand2(rng), rand01(rng)), L, dist, mlLiF, mlPdf)) continue;
                        float dec = evalLightDecay(lt.decay, dist);
                        if (dec <= 1e-5f) continue;
                        Li *= mlLiF * dec;
                    } else {
                        float2 xi = rand2(rng);
                        float3 sp = lt.pos
                                  + lt.axisU * ((xi.x * 2.0f - 1.0f) * lt.extra.x)
                                  + lt.axisV * ((xi.y * 2.0f - 1.0f) * lt.extra.y);
                        float3 toL = sp - pos;
                        float d2 = max(dot(toL, toL), 1e-4f);
                        dist = sqrt(d2);
                        L = toL / dist;
                        float cosL = dot(-L, normalize(lt.dir));
                        if (cosL <= 1e-5f) continue;
                        float dec = evalLightDecay(lt.decay, dist);
                        if (dec <= 1e-5f) continue;
                        float spread = clamp(lt.extra.z, 0.01f, 1.0f);
                        float spreadAtten = 1.0f;
                        if (spread < 0.999f) {
                            float minCos = cos(spread * 0.5f * PI);
                            spreadAtten = smoothstep(minCos, min(minCos + 0.15f, 1.0f), cosL);
                        }
                        float area = max(lt.extra.w, 1e-4f);
                        bool isNorm = ((lt.flags & 4u) != 0u);
                        Li *= (isNorm ? (cosL / d2) : (area * cosL / d2)) * dec * spreadAtten;
                    }

                    float blkVol = evalLightBlockers(lt, pos, pos + L * dist);
                    if (blkVol <= 1e-5f) continue;
                    Li *= blkVol;
                    float phase = evalHenyeyGreenstein(dot(rayDir, L), g);
                    float3 vis = castVolShd ? lerp(float3(1.0f, 1.0f, 1.0f), traceShadowTransmittanceRGB(pos, L, dist), saturate(lt.shadowDensity)) : float3(1.0f, 1.0f, 1.0f);
                    if (any(vis > 0.0f)) {
                        float3 trTotal = exp(-sigmaT * (t + dist));
                        locSum += Li * vis * trTotal * (phase / max(pdfT, 1e-7f));
                    }
                }
                accumIn += sigmaS * (locSum * (invN * lightPickScale));
            }
        }
    }

    // Match Arnold aiAtmosphereVolume: infinite SkyDome lights do not scatter in atmospheric volume
    accumIn *= affectCam;
    if (any(isnan(accumIn)) || any(isinf(accumIn))) accumIn = float3(0.0f, 0.0f, 0.0f);
    float vPeak = max(accumIn.r, max(accumIn.g, accumIn.b));
    if (vPeak > 20.0f) accumIn *= (20.0f / vPeak);
    return float4(max(accumIn, float3(0.0f, 0.0f, 0.0f)), trEndScalar);
}

// Evaluate BSDF-sampled ray hits against Quad Area Lights (enables razor-sharp mirror/glossy/refractive reflections!)
float3 evalAreaLightRayHits(float3 rayOrig, float3 rayDir, float tMaxHit, float prevBsdfPdf, bool prevSampledSpec, bool fromPrimaryBounce, uint prevObjId, float3 prevN) {
    if (gLightCount == 0u) return float3(0, 0, 0);
    uint maxEval = fromPrimaryBounce
        ? (((gSceneFlags & 2u) != 0u) ? 4u : ((gSppThisFrame >= 4u) ? 6u : 8u))
        : 2u;
    float3 accum = float3(0, 0, 0);
    for (uint i = 0u; i < gLightCount; ++i) {
        if (!isLightLinked(prevObjId, i)) continue;
        RtxLight lt = gLights[i];
        if (lt.type != 3u) continue;
        float indScale = fromPrimaryBounce ? 1.0f : lt.indirectScale;
        if (indScale <= 1e-5f) continue;
        float lobeScale = prevSampledSpec
            ? (((lt.flags & 2u) != 0u) ? lt.specScale : 0.0f)
            : (((lt.flags & 1u) != 0u) ? lt.diffScale : 0.0f);
        if (lobeScale <= 1e-5f) continue;

        float3 lDir = normalize(lt.dir);
        float denom = dot(rayDir, lDir);
        if (denom >= -1e-5f) continue; // Only hit emitting front side
        float tQ = dot(lt.pos - rayOrig, lDir) / denom;
        if (tQ <= 1e-3f || tQ >= tMaxHit) continue;

        float3 hp = rayOrig + rayDir * tQ;
        float3 rel = hp - lt.pos;
        float lu = dot(rel, lt.axisU);
        float lv = dot(rel, lt.axisV);
        if (abs(lu) > lt.extra.x || abs(lv) > lt.extra.y) continue;

        float cosL = -denom;
        float spread = clamp(lt.extra.z, 0.005f, 1.0f);
        float invS = (1.0f / spread) - 1.0f;
        float spreadP = invS * invS;
        float spreadNorm = 0.5f * (spreadP + 2.0f);
        float area = max(lt.extra.w, 1e-4f);
        float subArea = area;
        float spreadAtten = (spreadP > 1e-5f) ? (spreadNorm * pow(cosL, spreadP)) : 1.0f;
        if (spreadP >= 12.0f) {
            float minCos = clamp(exp(-9.21f / spreadP), 0.01f, 0.9999f);
            if (cosL <= minCos) continue;
            float tanHalf = sqrt(max(1.0f - minCos * minCos, 0.0f)) / minCos;
            float3 dPos = rayOrig - lt.pos;
            float h = max(dot(dPos, lDir), 1e-4f);
            float R = h * tanHalf;
            float pu = dot(dPos, lt.axisU);
            float pv = dot(dPos, lt.axisV);
            float uMin = max(-lt.extra.x, pu - R), uMax = min(lt.extra.x, pu + R);
            float vMin = max(-lt.extra.y, pv - R), vMax = min(lt.extra.y, pv + R);
            subArea = max((uMax - uMin) * (vMax - vMin), 1e-8f);
        }
        bool isNorm = ((lt.flags & 4u) != 0u);
        float dec = evalLightDecay(lt.decay, tQ);
        if (dec <= 1e-5f) continue;
        float blkRefl = evalLightBlockers(lt, rayOrig, hp);
        if (blkRefl <= 1e-5f) continue;
        float qShape = evalQuadSoftShape(lt, lu, lv);
        if (qShape <= 1e-5f) continue;
        float3 qTex = evalQuadColorTex(lt, lu, lv);
        float3 rad = lt.colorInt * qTex * (qShape * dec * blkRefl * spreadAtten * lobeScale * indScale / (isNorm ? area : 1.0f));
        float pickInv = 1.0f;
        if (gLightCount > maxEval && prevBsdfPdf >= 0.0f) {
            float wCur = evalLightImportanceW(lt, rayOrig, prevN, fromPrimaryBounce);
            if (wCur <= 1e-8f) {
                pickInv = 0.0f;
            } else if (fromPrimaryBounce) {
                uint nHigher = 0u;
                uint restCount = 0u;
                float topW[4] = { 0.0f, 0.0f, 0.0f, 0.0f };
                float wSumRest = 0.0f;
                [loop]
                for (uint li = 0u; li < gLightCount; ++li) {
                    if (!isLightLinked(prevObjId, li)) continue;
                    float wj = (li == i) ? wCur : evalLightImportanceW(gLights[li], rayOrig, prevN, true);
                    if (wj <= 1e-8f) continue;
                    if (li != i && (wj > wCur || (wj == wCur && li < i))) ++nHigher;
                    uint minK = 0u;
                    float minW = topW[0];
                    if (topW[1] < minW) { minK = 1u; minW = topW[1]; }
                    if (topW[2] < minW) { minK = 2u; minW = topW[2]; }
                    if (topW[3] < minW) { minK = 3u; minW = topW[3]; }
                    float feedW = wj;
                    if (wj > minW) {
                        feedW = minW;
                        topW[minK] = wj;
                    }
                    if (feedW > 1e-8f) {
                        wSumRest += feedW;
                        ++restCount;
                    }
                }
                if (nHigher < 4u || restCount <= 1u) {
                    pickInv = 1.0f;
                } else {
                    pickInv = (2.0f * wCur) / max(wSumRest, 1e-8f);
                }
            } else {
                float wSumAll = wCur;
                [loop]
                for (uint li = 0u; li < gLightCount; ++li) {
                    if (li == i || !isLightLinked(prevObjId, li)) continue;
                    wSumAll += evalLightImportanceW(gLights[li], rayOrig, prevN, false);
                }
                pickInv = wCur / max(wSumAll, 1e-8f);
            }
        }
        float lightPdf = (tQ * tQ / max(subArea * cosL, 1e-8f)) * pickInv;
        if (spreadP < 12.0f) {
            float3 dPosO = rayOrig - lt.pos;
            float hO = dot(dPosO, lDir);
            bool nearQuad = ((gSceneFlags & 2u) == 0u) && ((dot(dPosO, dPosO) < 9.0f * area) || (hO < 2.0f * max(lt.extra.x, lt.extra.y)));
            if (nearQuad) {
                SphQuad sq = initSphQuad(rayOrig, lt.pos, lt.axisU, lt.axisV, lt.extra.x, lt.extra.y);
                if (sq.S > 1e-4f) lightPdf = (1.0f / sq.S) * pickInv;
            }
        }
        float wMis = (prevBsdfPdf < 0.0f) ? 1.0f : misWeight(prevBsdfPdf, lightPdf);
        accum += rad * wMis;
    }
    return accum;
}

// Approximate pre-integrated EnvBRDF specular albedo for NVIDIA DLSS Ray Reconstruction
float3 envBRDFApprox(float3 F0, float roughness, float NdotV) {
    float4 c0 = float4(-1.0f, -0.0275f, -0.572f, 0.022f);
    float4 c1 = float4(1.0f, 0.0425f, 1.04f, -0.04f);
    float4 r = roughness * c0 + c1;
    float a004 = min(r.x * r.x, exp2(-9.28f * NdotV)) * r.x + r.y;
    float2 AB = float2(-1.04f, 1.04f) * a004 + r.zw;
    return saturate(F0 * AB.x + AB.y);
}

// Sample thin-lens aperture disk/polygon matching Arnold persp_camera DOF parameters:
//   blades < 3: exact Shirley-Chiu concentric circular disk
//   blades >= 3: exact uniform regular N-gon with optional blade curvature, rotation & aspect ratio
float2 sampleThinLensAperture(float2 u, uint blades, float rotRad, float curvature, float aspect) {
    float2 d;
    if (blades < 3u) {
        float2 o = 2.0f * u - 1.0f;
        if (abs(o.x) < 1e-6f && abs(o.y) < 1e-6f) {
            d = float2(0.0f, 0.0f);
        } else {
            float r, theta;
            if (abs(o.x) > abs(o.y)) {
                r = o.x;
                theta = (PI * 0.25f) * (o.y / o.x);
            } else {
                r = o.y;
                theta = (PI * 0.5f) - (PI * 0.25f) * (o.x / o.y);
            }
            d = float2(r * cos(theta), r * sin(theta));
        }
    } else {
        float n = float(min(blades, 40u));
        float sectorF = u.x * n;
        float k = floor(min(sectorF, n - 1.0f));
        float u0 = frac(sectorF);
        float u1 = u.y;
        float a0 = (k / n) * TWO_PI;
        float a1 = ((k + 1.0f) / n) * TWO_PI;
        float2 v0 = float2(cos(a0), sin(a0));
        float2 v1 = float2(cos(a1), sin(a1));
        float rTri = sqrt(max(u0, 0.0f));
        float2 pPoly = rTri * lerp(v0, v1, u1);
        if (abs(curvature) > 1e-4f) {
            float rPoly = length(pPoly);
            if (rPoly > 1e-6f) {
                float2 dirP = pPoly / rPoly;
                float edgeFactor = clamp(curvature, -1.0f, 1.0f);
                float rTarget = (edgeFactor >= 0.0f)
                    ? lerp(rPoly, rTri, edgeFactor)
                    : rPoly * (1.0f + edgeFactor * 0.45f * sin(u1 * PI));
                pPoly = dirP * max(rTarget, 0.0f);
            }
        }
        d = pPoly;
    }
    if (abs(rotRad) > 1e-5f) {
        float c = cos(rotRad);
        float s = sin(rotRad);
        d = float2(d.x * c - d.y * s, d.x * s + d.y * c);
    }
    float ar = clamp(aspect, 0.1f, 10.0f);
    if (abs(ar - 1.0f) > 1e-4f) {
        float invSqrtAr = rsqrt(ar);
        d.x *= invSqrtAr;
        d.y /= invSqrtAr;
    }
    return d;
}

// --- Unified DX12 aiToon / layered aiLayerRgba / Lambert / surfaceShader evaluator ---
// Matches ai_toon_surface.ogsfx PS_Main 100% verbatim while replacing 4K shadow maps with crisp DXR shadow rays!
float3 evalToonBaseTonemap(RtxToonData td, float t) {
    float u = saturate(t);
    if (td.baseRampTexIdx >= 0) {
        return sampleLut1D(td.baseRampTexIdx, u).rgb;
    }
    return float3(u, u, u);
}

float3 evalToonSpecTonemap(RtxToonData td, float t) {
    float u = saturate(t);
    if (td.specRampTexIdx >= 0) {
        return sampleLut1D(td.specRampTexIdx, u).rgb;
    }
    return float3(u, u, u);
}

float evalToonSpecLobe(RtxToonData td, float3 N, float3 L, float3 V, float rough) {
    if (rough <= 1e-4f) return 0.0f;
    float ndotl = dot(N, L);
    float ndotv = dot(N, V);
    if (ndotl <= 0.0f || ndotv <= 0.0f) return 0.0f;
    float3 H = normalize(L + V);
    float ndoth = max(dot(N, H), 0.0f);
    float r = clamp(rough, 0.02f, 1.0f);
    float a = r * r;

    if (abs(td.specAnisotropy) < 1e-4f) {
        float a2 = a * a;
        float denom = ndoth * ndoth * (a2 - 1.0f) + 1.0f;
        float D = a2 / (PI * denom * denom);
        float g1L = (2.0f * ndotl) / (ndotl + sqrt(a2 + (1.0f - a2) * ndotl * ndotl));
        float g1V = (2.0f * ndotv) / (ndotv + sqrt(a2 + (1.0f - a2) * ndotv * ndotv));
        return (D * g1L * g1V) / (4.0f * max(ndotv, 1e-4f));
    }

    float an = clamp(td.specAnisotropy, -0.99f, 0.99f);
    float aspect = sqrt(max(1.0f - abs(an), 0.01f));
    float ax = max((an >= 0.0f) ? (a / aspect) : (a * aspect), 1e-4f);
    float ay = max((an >= 0.0f) ? (a * aspect) : (a / aspect), 1e-4f);

    float3 T, B;
    buildOrthonormalBasis(N, T, B);
    if (abs(td.specRotation) > 1e-5f) {
        float phi = td.specRotation * 2.0f * PI;
        float cp = cos(phi);
        float sp = sin(phi);
        float3 Tr = T * cp + B * sp;
        float3 Br = -T * sp + B * cp;
        T = Tr;
        B = Br;
    }

    float th = dot(T, H);
    float bh = dot(B, H);
    float d = (th * th) / (ax * ax) + (bh * bh) / (ay * ay) + ndoth * ndoth;
    float D = 1.0f / (PI * ax * ay * d * d);

    float tl = dot(T, L);
    float bl = dot(B, L);
    float tv = dot(T, V);
    float bv = dot(B, V);
    float lamL = 0.5f * (-1.0f + sqrt(1.0f + ((ax * tl) * (ax * tl) + (ay * bl) * (ay * bl)) / max(ndotl * ndotl, 1e-6f)));
    float lamV = 0.5f * (-1.0f + sqrt(1.0f + ((ax * tv) * (ax * tv) + (ay * bv) * (ay * bv)) / max(ndotv * ndotv, 1e-6f)));
    float g1L = 1.0f / (1.0f + lamL);
    float g1V = 1.0f / (1.0f + lamV);
    return (D * g1L * g1V) / (4.0f * max(ndotv, 1e-4f));
}

// Ultra-fast single-ray DXR shadow test for aiToon / Lambert surfaces
// (hardware-terminated ACCEPT_FIRST_HIT_AND_END_SEARCH; skips 8-step dielectric/volume marching!)
float traceToonShadowFast(float3 origin, float3 dir, float maxDist = 1e15f) {
    RayDesc ray;
    ray.Origin = origin;
    ray.Direction = dir;
    ray.TMin = 1e-3f;
    ray.TMax = maxDist;
    const bool opaqueOnly = ((gSceneFlags & 1u) == 0u);
    if (opaqueOnly) {
        RayQuery<RAY_FLAG_FORCE_OPAQUE | RAY_FLAG_ACCEPT_FIRST_HIT_AND_END_SEARCH | RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> q;
        q.TraceRayInline(gScene, RAY_FLAG_FORCE_OPAQUE | RAY_FLAG_ACCEPT_FIRST_HIT_AND_END_SEARCH, 0x02u, ray);
        q.Proceed();
        return (q.CommittedStatus() == COMMITTED_TRIANGLE_HIT) ? 0.0f : 1.0f;
    }
    RayQuery<RAY_FLAG_ACCEPT_FIRST_HIT_AND_END_SEARCH | RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> q;
    q.TraceRayInline(gScene, RAY_FLAG_ACCEPT_FIRST_HIT_AND_END_SEARCH, 0x02u, ray);
    while (q.Proceed()) {
        if (q.CandidateType() == CANDIDATE_NON_OPAQUE_TRIANGLE) {
            uint cTriIdx = gInstanceFirstTri[q.CandidateInstanceID()] + q.CandidatePrimitiveIndex();
            float op = evalHitOpacity(cTriIdx, q.CandidateInstanceContributionToHitGroupIndex(), q.CandidateTriangleBarycentrics(), dir, q.CandidateObjectToWorld3x4(), q.CandidateWorldToObject3x4(), false);
            if (op >= 0.35f) {
                q.CommitNonOpaqueTriangleHit();
            }
        }
    }
    return (q.CommittedStatus() == COMMITTED_TRIANGLE_HIT) ? 0.0f : 1.0f;
}

// Evaluate one unified scene light (directional, point, spot, quad/disk area) for aiToon:
// honors Maya Light Linking, Arnold aiLightBlocker filters, decay, spread, disk/quad shapes, and per-light shadows.
// Kept lean and single-call-site so DX12 PSO compilation stays fast with zero register-array spills.
bool evalSingleToonLight(
    uint li, uint objId, float3 worldPos, float3 N, float3 gN, float hitT,
    inout uint rng, out float3 outL, out float3 outTint, out float3 outDiffVec,
    out float outDiffIrrad, out float outSpecLum, out float outLitNdotL, out uint outEmitFlags,
    inout bool usedStochastic
) {
    outL = float3(0.0f, 1.0f, 0.0f);
    outTint = float3(0.0f, 0.0f, 0.0f);
    outDiffVec = float3(0.0f, 0.0f, 0.0f);
    outDiffIrrad = 0.0f;
    outSpecLum = 0.0f;
    outLitNdotL = 0.0f;
    outEmitFlags = 0u;

    if (!isLightLinked(objId, li)) return false;

    RtxLight lt = gLights[li];
    uint emitFlags = lt.flags & 3u;
    if (emitFlags == 0u || lt.type == 4u) return false;

    float maxC = max(lt.colorInt.r, max(lt.colorInt.g, lt.colorInt.b));
    if (maxC <= 1e-6f) return false;

    float3 L = float3(0.0f, 1.0f, 0.0f);
    float dist = 1e15f;
    float3 lSamplePos = worldPos;
    float3 Li = lt.colorInt;

    if (lt.type == 0u) {
        if (lt.extra.x > 0.0f) usedStochastic = true;
        L = sampleDistantLight(lt, float2(0,0), false, rng);
        lSamplePos = worldPos + L * 1e5f;
    } else if (lt.type == 1u || lt.type == 2u) {
        float3 toL = lt.pos - worldPos;
        float d2 = max(dot(toL, toL), 1e-4f);
        dist = sqrt(d2);
        L = toL / dist;
        lSamplePos = lt.pos;
        float dec = evalLightDecay(lt.decay, dist);
        if (dec <= 1e-5f) return false;
        Li *= dec / max(d2, lt.radius * lt.radius + 1e-4f);
        if (lt.type == 2u) {
            float cosT = dot(-L, normalize(lt.dir));
            if (cosT <= lt.extra.x) return false;
            float atten = (lt.extra.y > lt.extra.x + 1e-5f) ? smoothstep(lt.extra.x, lt.extra.y, cosT) : 1.0f;
            if (lt.extra.z > 1e-4f) atten *= pow(max(cosT, 0.0f), lt.extra.z);
            Li *= atten;
        }
    } else {
        // Quad or Disk area light (type == 3u):
        // Integrate 4 stratified samples (Vogel disk / 2x2 quad) BEFORE feeding average irradiance into
        // base_tonemap / specular_tonemap, matching Arnold aiToon (avoids Jensen's-inequality salt-and-pepper
        // speckling when a large area/disk light straddles the surface tangent plane!).
        usedStochastic = true;
        float3 lDir = normalize(lt.dir);
        if (dot(worldPos - lt.pos, lDir) <= 1e-4f) return false;
        float2 xi0 = rand2(rng);
        float rot = TWO_PI * rand01(rng);
        float rShape = float(lt.quadShapePacked & 0xFFFFu) * (1.0f / 65535.0f);
        float sShape = float(lt.quadShapePacked >> 16u) * (1.0f / 65535.0f);
        bool isPureDisk = (rShape >= 0.999f && sShape <= 1e-4f);
        float area = max(lt.extra.w, 1e-4f);
        float effArea = isPureDisk ? (0.25f * PI * area) : area;
        bool isNorm = ((lt.flags & 4u) != 0u);
        float spread = clamp(lt.extra.z, 0.01f, 1.0f);
        bool hasSpread = (spread < 0.999f);
        float spreadP = hasSpread ? (3.0f / (spread * spread) - 3.0f) : 0.0f;
        float spreadNorm = 0.5f * (spreadP + 2.0f);
        bool hasBlocker = (gLightBlockerCount != 0u && (lt.blockerMaskLo != 0u || lt.blockerMaskHi != 0u));
        bool doShadow = (((lt.flags & 8u) != 0u) && gToonCastShadows != 0u && lt.shadowDensity > 0.0f);
        float shdEps = max(2e-3f, hitT * 1.5e-4f);

        float3 dVecSum = float3(0.0f, 0.0f, 0.0f);
        float3 liSum = float3(0.0f, 0.0f, 0.0f);
        float3 lDirSum = float3(0.0f, 0.0f, 0.0f);
        float litNdotLSum = 0.0f;
        float diffScale = (gToonEnergyConserving != 0u) ? INV_PI : 1.0f;
        float dMul = diffScale * max(lt.diffScale, 0.0f);

        [loop]
        for (uint k = 0u; k < 4u; ++k) {
            float su, sv;
            if (isPureDisk) {
                float rad = sqrt(saturate((float(k) + xi0.x) * 0.25f));
                float ang = rot + float(k) * 2.39996323f + xi0.y * 0.5f;
                su = rad * cos(ang) * lt.extra.x;
                sv = rad * sin(ang) * lt.extra.y;
            } else {
                float qx = (float(k & 1u) + xi0.x) * 0.5f;
                float qy = (float(k >> 1u) + xi0.y) * 0.5f;
                su = (qx * 2.0f - 1.0f) * lt.extra.x;
                sv = (qy * 2.0f - 1.0f) * lt.extra.y;
            }
            float3 sp = lt.pos + lt.axisU * su + lt.axisV * sv;
            float3 toL = sp - worldPos;
            float d2 = max(dot(toL, toL), 1e-4f);
            float distK = sqrt(d2);
            float3 Lk = toL / distK;
            float ndotlK = max(dot(N, Lk), 0.0f);
            if (ndotlK <= 0.0f) continue;
            float cosL = dot(-Lk, lDir);
            if (cosL <= 1e-5f) continue;
            float dec = evalLightDecay(lt.decay, distK);
            if (dec <= 1e-5f) continue;
            float spreadAtten = hasSpread ? (spreadNorm * pow(cosL, spreadP)) : 1.0f;
            float attenK = spreadAtten * dec * (isNorm ? (cosL / d2) : (effArea * cosL / d2));
            if (hasBlocker) {
                float blkK = evalLightBlockers(lt, worldPos, sp);
                if (blkK <= 1e-5f) continue;
                attenK *= blkK;
            }
            float shdVisK = 1.0f;
            if (doShadow) {
                float3 shdOrig = worldPos + gN * shdEps + Lk * 1e-3f;
                float visK = traceToonShadowFast(shdOrig, Lk, max(distK - 2e-3f, 1e-3f));
                shdVisK = lerp(1.0f, visK, saturate(lt.shadowDensity));
                if (shdVisK <= 1e-5f) continue;
            }
            float3 LiK = lt.colorInt * (attenK * shdVisK);
            liSum += LiK;
            dVecSum += LiK * (ndotlK * dMul);
            lDirSum += Lk * (attenK * shdVisK * ndotlK);
            litNdotLSum += ndotlK * shdVisK;
        }

        if (litNdotLSum <= 1e-6f) return false;
        float3 dVecAvg = dVecSum * 0.25f;
        float3 liAvg = liSum * 0.25f;
        float lLen = length(lDirSum);
        outL = (lLen > 1e-6f) ? (lDirSum / lLen) : normalize(lt.pos - worldPos);
        outTint = lt.colorInt / maxC;
        outDiffVec = dVecAvg;
        outDiffIrrad = luminance(dVecAvg);
        outSpecLum = luminance(liAvg) * max(lt.specScale, 0.0f);
        outLitNdotL = litNdotLSum * 0.25f;
        outEmitFlags = emitFlags;
        return true;
    }

    float ndotl = max(dot(N, L), 0.0f);
    if (ndotl <= 0.0f) return false;

    if (gLightBlockerCount != 0u && (lt.blockerMaskLo != 0u || lt.blockerMaskHi != 0u)) {
        float blk = evalLightBlockers(lt, worldPos, lSamplePos);
        if (blk <= 1e-5f) return false;
        Li *= blk;
    }

    float shadowVis = 1.0f;
    if (((lt.flags & 8u) != 0u) && gToonCastShadows != 0u && lt.shadowDensity > 0.0f) {
        float3 shdOrig = worldPos + gN * max(2e-3f, hitT * 1.5e-4f) + L * 1e-3f;
        float vis = traceToonShadowFast(shdOrig, L, max(dist - 2e-3f, 1e-3f));
        shadowVis = lerp(1.0f, vis, saturate(lt.shadowDensity));
        if (shadowVis <= 1e-5f) return false;
    }
    Li *= shadowVis;

    float diffScale = (gToonEnergyConserving != 0u) ? INV_PI : 1.0f;
    float3 dVec = Li * (ndotl * diffScale * max(lt.diffScale, 0.0f));
    outL = L;
    outTint = lt.colorInt / maxC;
    outDiffVec = dVec;
    outDiffIrrad = luminance(dVec);
    outSpecLum = luminance(Li) * max(lt.specScale, 0.0f);
    outLitNdotL = ndotl * shadowVis;
    outEmitFlags = emitFlags;
    return true;
}

float4 evalToonSurface(
    RtxMaterial mat, RtxToonData td, float3 worldPos, float3 shadN, float3 geomN,
    float2 uv, float2 uv1, float3 V, float hitT, uint objId, inout uint rng, out bool usedStochastic
) {
    usedStochastic = false;
    float3 N = normalize(shadN);
    if (dot(N, V) < 0.0f) N = -N;
    float3 gN = geomN;
    if (dot(gN, V) < 0.0f) gN = -gN;

    float4 projSample = float4(0.0f, 0.0f, 0.0f, 0.0f);
    if (td.projTexIdx >= 0) {
        float2 puv = mul(td.projMatrix, float4(worldPos, 1.0f)).xy;
        projSample = sampleMatTex(td.projTexIdx, puv);
    }

    float outAlpha = saturate(mat.opacity);
    if (td.opacitySource == 1 && mat.opacityTexIdx >= 0) {
        outAlpha = saturate(sampleMatTex(mat.opacityTexIdx, uv).r);
    } else if (td.opacitySource == 2 && td.projTexIdx >= 0) {
        outAlpha = saturate(projSample.a);
    }
    if (outAlpha < 0.004f) {
        return float4(0.0f, 0.0f, 0.0f, 0.0f);
    }

    // Fast path for pure unlit surfaceShader (sky dome, clouds, HUD cards, engine flames -> zero shadow rays!)
    if (td.toonMode == 3) {
        float3 col = mat.emissionColor * mat.emissionWeight;
        if (td.highlightTexIdx >= 0) {
            col *= sampleMatTex(td.highlightTexIdx, uv).rgb;
        } else if (mat.baseTexIdx >= 0) {
            col *= sampleMatTex(mat.baseTexIdx, uv).rgb;
        }
        if (td.clampOutput != 0) col = saturate(col);
        return float4(max(col, float3(0.0f, 0.0f, 0.0f)), outAlpha);
    }

    const bool hasLayeredStack = (td.toonMode == 1) && (mat.projLayerCount > 0u);

    const bool pureFlatUnlit = (td.toonMode == 1)
        && !hasLayeredStack
        && (td.highlightMix >= 0.999f)
        && (td.highlightSource == 2)
        && (td.highlightFacingTexIdx < 0)
        && (td.rimWeight <= 0.0f);
    if (pureFlatUnlit) {
        float3 hiCol = mat.specColor;
        if (td.highlightTexIdx >= 0) {
            hiCol *= sampleMatTex(td.highlightTexIdx, uv).rgb;
        }
        if (mat.emissionWeight > 0.0f) {
            hiCol += mat.emissionColor * mat.emissionWeight;
        }
        if (td.clampOutput != 0) hiCol = saturate(hiCol);
        return float4(max(hiCol, float3(0.0f, 0.0f, 0.0f)), outAlpha);
    }

    float effRough = (td.projTarget == 2 && td.projTexIdx >= 0) ? projSample.r : mat.specRoughness;
    float2 keyUv = ((mat.flags & 16u) != 0u) ? uv1 : uv;
    float3 keyCol = mat.baseColor;
    if (mat.baseTexIdx >= 0) {
        keyCol *= sampleMatTex(mat.baseTexIdx, keyUv).rgb;
    }

    const uint nLayers = hasLayeredStack ? min(mat.projLayerCount, 8u) : 0u;
    bool needLighting = false;
    if (hasLayeredStack) {
        [loop]
        for (uint li = 0u; li < nLayers; ++li) {
            uint mta = (gProjLayers[mat.projLayerStart + li].flags >> 4u) & 15u;
            if (mta == 1u || mta == 2u || mta == 5u) {
                needLighting = true;
                break;
            }
        }
    } else {
        needLighting = !((td.toonMode == 1) && (td.shadowMix <= 0.0f) && (td.rimWeight <= 0.0f) &&
                         (td.highlightMix <= 0.0f || td.highlightSource == 2 || td.highlightSource == 3));
    }

    float stackLightMask[8] = { 0.0f, 0.0f, 0.0f, 0.0f, 0.0f, 0.0f, 0.0f, 0.0f };
    float3 diffAccum = float3(0.0f, 0.0f, 0.0f);
    float3 specAccum = float3(0.0f, 0.0f, 0.0f);
    float maxLitNdotL = 0.0f;

    // Single unified light loop shared by BOTH hasLayeredStack and legacy toonMode 0/1:
    // zero struct-array register pressure and single call site for shadow + blocker + area sampling.
    if (needLighting) {
        if (gLightCount > 0u) {
            [loop]
            for (uint i = 0u; i < gLightCount; ++i) {
                float3 evL, evTint, evDiffVec;
                float evDiffIrrad, evSpecLum, evLitNdotL;
                uint evEmitFlags;
                if (!evalSingleToonLight(i, objId, worldPos, N, gN, hitT, rng,
                                         evL, evTint, evDiffVec, evDiffIrrad, evSpecLum, evLitNdotL, evEmitFlags,
                                         usedStochastic)) {
                    continue;
                }
                maxLitNdotL = max(maxLitNdotL, evLitNdotL);
                if (hasLayeredStack) {
                    [loop]
                    for (uint li = 0u; li < nLayers; ++li) {
                        RtxWorldProjLayer pl = gProjLayers[mat.projLayerStart + li];
                        uint mta = (pl.flags >> 4u) & 15u;
                        if (mta == 1u && (evEmitFlags & 1u) != 0u) {
                            float u = saturate(evDiffIrrad);
                            float tone = (pl.projTexIdx >= 0) ? sampleLut1D(pl.projTexIdx, u).r : u;
                            stackLightMask[li] += tone * evTint.r;
                        } else if (mta == 2u && (evEmitFlags & 2u) != 0u && pl.alpha > 0.0f && evSpecLum > 0.0f) {
                            float4 v3 = projParamVec(pl.worldToProjUv, 3u);
                            RtxToonData tmpTd = td;
                            tmpTd.specAnisotropy = v3.z;
                            tmpTd.specRotation = v3.w;
                            float layerRough = (td.projTarget == 2 && td.projTexIdx >= 0) ? projSample.r : pl.outsideVal;
                            float sVal = evalToonSpecLobe(tmpTd, N, evL, V, layerRough) * evSpecLum;
                            float u = saturate(sVal);
                            float sTone = (pl.projTexIdx >= 0) ? sampleLut1D(pl.projTexIdx, u).r : u;
                            stackLightMask[li] += sTone * evTint.r;
                        }
                    }
                } else {
                    if ((evEmitFlags & 1u) != 0u) {
                        if (td.baseRampTexIdx >= 0 || td.toonMode == 1) {
                            float3 tone = evalToonBaseTonemap(td, evDiffIrrad);
                            diffAccum += tone * evTint;
                        } else {
                            diffAccum += evDiffVec;
                        }
                    }
                    if ((evEmitFlags & 2u) != 0u && mat.specWeight > 0.0f && evSpecLum > 0.0f) {
                        float sVal = evalToonSpecLobe(td, N, evL, V, effRough) * evSpecLum;
                        float3 sTone = evalToonSpecTonemap(td, sVal);
                        specAccum += sTone * evTint;
                    }
                }
            }
        } else {
            float ndotl = max(dot(N, V), 0.0f);
            maxLitNdotL = ndotl;
            if (hasLayeredStack) {
                [loop]
                for (uint li = 0u; li < nLayers; ++li) {
                    RtxWorldProjLayer pl = gProjLayers[mat.projLayerStart + li];
                    uint mta = (pl.flags >> 4u) & 15u;
                    if (mta == 1u) {
                        float u = saturate(ndotl);
                        stackLightMask[li] = (pl.projTexIdx >= 0) ? sampleLut1D(pl.projTexIdx, u).r : u;
                    } else if (mta == 2u && pl.alpha > 0.0f) {
                        float4 v3 = projParamVec(pl.worldToProjUv, 3u);
                        RtxToonData tmpTd = td;
                        tmpTd.specAnisotropy = v3.z;
                        tmpTd.specRotation = v3.w;
                        float layerRough = (td.projTarget == 2 && td.projTexIdx >= 0) ? projSample.r : pl.outsideVal;
                        float u = saturate(evalToonSpecLobe(tmpTd, N, V, V, layerRough));
                        stackLightMask[li] = (pl.projTexIdx >= 0) ? sampleLut1D(pl.projTexIdx, u).r : u;
                    }
                }
            } else {
                diffAccum = evalToonBaseTonemap(td, ndotl);
                if (mat.specWeight > 0.0f) {
                    specAccum = evalToonSpecTonemap(td, evalToonSpecLobe(td, N, V, V, effRough));
                }
            }
        }
    }

    // Multi-layer aiLayerRgba GPU toon stack: supports arbitrary ordered layers (midtone + shadow + rim + highlight),
    // aiAdd/aiMultiply/aiSubtract combiners, UV1 ("mask") ramps, and live per-pixel aiCellNoise specular masks.
    if (hasLayeredStack) {
        float ndotv = saturate(dot(N, V));
        float3 result = keyCol;

        [loop]
        for (uint li = 0u; li < nLayers; ++li) {
            RtxWorldProjLayer pl = gProjLayers[mat.projLayerStart + li];
            uint blendOp = pl.flags & 15u;
            uint maskTypeA = (pl.flags >> 4u) & 15u;
            bool invertA = ((pl.flags & 256u) != 0u);
            uint combineOp = (pl.flags >> 9u) & 7u;
            bool invertB = ((pl.flags & 4096u) != 0u);
            bool colUv1 = ((pl.flags & 8192u) != 0u);
            bool maskBUv1 = ((pl.flags & 16384u) != 0u);
            bool maskBCell = ((pl.flags & 32768u) != 0u);
            bool hasExtraFacing = ((pl.flags & 65536u) != 0u);
            bool maskBAlpha = ((pl.flags & 131072u) != 0u);

            float4 v0 = (maskTypeA != 4u) ? projParamVec(pl.worldToProjUv, 0u) : float4(0, 0, 0, -1);
            float4 v1 = (maskTypeA != 4u) ? projParamVec(pl.worldToProjUv, 1u) : float4(0, 0, 0, 0);
            float4 v2 = (maskTypeA != 4u) ? projParamVec(pl.worldToProjUv, 2u) : float4(0, 0, 0, 0);
            float4 v3 = (maskTypeA != 4u) ? projParamVec(pl.worldToProjUv, 3u) : float4(0, 0, 0, 0);

            float maskA = 1.0f;
            if (maskTypeA == 0u) {
                maskA = saturate(pl.alpha);
            } else if (maskTypeA == 1u || maskTypeA == 2u) {
                maskA = saturate(stackLightMask[li] * pl.alpha);
            } else if (maskTypeA == 3u) {
                maskA = (pl.projTexIdx >= 0) ? sampleLut1D(pl.projTexIdx, ndotv).r : ndotv;
                maskA = saturate(maskA * pl.alpha);
            } else if (maskTypeA == 4u) {
                float2 puv = mul(pl.worldToProjUv, float4(worldPos, 1.0f)).xy;
                maskA = (pl.projTexIdx >= 0) ? saturate(sampleMatTex(pl.projTexIdx, puv).r) : 0.0f;
            } else if (maskTypeA == 5u) {
                float fresnel = 1.0f - ndotv;
                float edge = 1.0f - clamp(pl.outsideVal, 0.001f, 0.999f);
                maskA = smoothstep(edge - 0.02f, edge + 0.02f, fresnel) * step(0.001f, maxLitNdotL) * pl.alpha;
            }
            if (invertA) {
                maskA = 1.0f - maskA;
            }
            if (hasExtraFacing && !maskBCell) {
                int efIdx = (int)round(v0.w);
                if (efIdx >= 0) {
                    maskA *= sampleLut1D(efIdx, ndotv).r;
                }
            }

            float maskB = 1.0f;
            if (combineOp != 0u) {
                float2 uvB = maskBUv1 ? uv1 : uv;
                if (maskBCell) {
                    float3 np = (abs(v3.y - 3.0f) < 0.5f ? float3(uvB, 0.0f) : worldPos) * v0.xyz + v1.xyz
                              + float3(v3.x, v3.x * 0.73f, v3.x * 1.31f);
                    float cn = evalArnoldCellNoise3D(np, (int)round(v0.w), (int)round(v2.w), v1.w, v2.x, v2.z, v2.y);
                    maskB = (pl.uvMaskTexIdx >= 0) ? sampleLut1D(pl.uvMaskTexIdx, cn).r : cn;
                } else if (pl.uvMaskTexIdx >= 0) {
                    float4 ms = sampleMatTex(pl.uvMaskTexIdx, uvB);
                    maskB = maskBAlpha ? ms.a : ms.r;
                } else {
                    maskB = (maskTypeA != 2u && maskTypeA != 5u) ? pl.outsideVal : 1.0f;
                }
                if (invertB) {
                    maskB = 1.0f - maskB;
                }
            }

            float mask = maskA;
            if (combineOp == 1u) mask = maskA * maskB;
            else if (combineOp == 2u) mask = maskA + maskB;
            else if (combineOp == 3u) mask = maskA - maskB;
            else if (combineOp == 4u) mask = maskB - maskA;
            else if (combineOp == 5u) mask = maskB;
            else if (combineOp == 6u) mask = max(maskA, maskB);
            else if (combineOp == 7u) mask = min(maskA, maskB);
            mask = saturate(mask);

            float3 layerCol = pl.color;
            if (pl.colorTexIdx >= 0) {
                layerCol *= sampleMatTex(pl.colorTexIdx, colUv1 ? uv1 : uv).rgb;
            }

            if (blendOp == 1u) {
                result = result + layerCol * mask;
            } else if (blendOp == 2u) {
                result = lerp(result, result * layerCol, mask);
            } else if (blendOp == 3u) {
                result = lerp(result, 1.0f - (1.0f - result) * (1.0f - layerCol), mask);
            } else if (blendOp == 4u) {
                result = lerp(result, result - layerCol, mask);
            } else {
                result = lerp(result, layerCol, mask);
            }
        }

        if (mat.emissionWeight > 0.0f) {
            result += mat.emissionColor * mat.emissionWeight;
        }
        if (td.clampOutput != 0) {
            result = saturate(result);
        }
        return float4(max(result, float3(0.0f, 0.0f, 0.0f)), outAlpha);
    }

    float3 result = float3(0.0f, 0.0f, 0.0f);
    if (td.toonMode == 1) {
        float ndotv = saturate(dot(N, V));
        float3 shdCol = td.shadowColor;
        if (td.shadowTexIdx >= 0) {
            shdCol *= sampleMatTex(td.shadowTexIdx, uv).rgb;
        }
        float litMask = saturate(diffAccum.r * mat.baseWeight);
        float shdMask = (td.shadowInvert != 0) ? (1.0f - litMask) : litMask;
        if (td.shadowFacingTexIdx >= 0) {
            shdMask *= sampleLut1D(td.shadowFacingTexIdx, ndotv).r;
        }
        result = lerp(keyCol, shdCol, saturate(shdMask * td.shadowMix));

        if (td.rimWeight > 0.0f && td.rimWidth < 0.0f) {
            float rimMask = (td.shadowFacingTexIdx >= 0) ? sampleLut1D(td.shadowFacingTexIdx, ndotv).g : 0.0f;
            result = lerp(result, td.rimColor, saturate(rimMask * td.rimWeight));
        }

        if (td.highlightMix > 0.0f) {
            float hiMask = 0.0f;
            if (td.highlightSource == 3) {
                hiMask = (td.projTexIdx >= 0) ? saturate(projSample.r) : 0.0f;
            } else if (td.highlightSource == 2) {
                hiMask = 1.0f;
            } else if (td.highlightSource == 1) {
                hiMask = litMask;
            } else if (mat.specWeight > 0.0f) {
                hiMask = saturate(specAccum.r * mat.specWeight);
            }
            if (td.highlightFacingTexIdx >= 0) {
                hiMask *= sampleLut1D(td.highlightFacingTexIdx, ndotv).r;
            }
            float3 hiCol = mat.specColor;
            if (td.highlightTexIdx >= 0) {
                hiCol *= sampleMatTex(td.highlightTexIdx, uv).rgb;
            }
            result = lerp(result, hiCol, saturate(hiMask * td.highlightMix));
        }
    } else {
        float3 diffTerm = keyCol * mat.baseWeight * (diffAccum + float3(td.indirectDiffuse, td.indirectDiffuse, td.indirectDiffuse));
        float3 specTerm = mat.specColor * mat.specWeight * specAccum;
        result = diffTerm + specTerm;
    }

    if (td.rimWeight > 0.0f && td.rimWidth > 0.0f) {
        float ndotv = saturate(dot(N, V));
        float fresnel = 1.0f - ndotv;
        float edge = 1.0f - clamp(td.rimWidth, 0.001f, 0.999f);
        float rimMask = smoothstep(edge - 0.02f, edge + 0.02f, fresnel) * step(0.001f, maxLitNdotL);
        float3 rCol = lerp(td.rimColor, td.rimColor * keyCol, saturate(td.rimTint));
        result += rCol * td.rimWeight * rimMask;
    }

    if (mat.emissionWeight > 0.0f) {
        result += mat.emissionColor * mat.emissionWeight;
    }

    if (td.clampOutput != 0) {
        result = saturate(result);
    }

    return float4(max(result, float3(0.0f, 0.0f, 0.0f)), outAlpha);
}

[numthreads(8, 8, 1)]
void main(uint3 tid : SV_DispatchThreadID) {
    if (tid.x >= gWidth || tid.y >= gHeight) return;

    const bool dofActive = (gDofApertureRadius > 1e-5f && gDofFocusDist > 1e-4f);
    float3 sumDiff = float3(0, 0, 0);
    float3 sumSpec = float3(0, 0, 0);
    float4 sumVolFog = float4(0, 0, 0, 0);
    float sumAlpha = 0.0f;
    float3 sumAlbedo = float3(0, 0, 0);
    float3 sumNormal = float3(0, 0, 0);
    float3 firstAlbedo = float3(0, 0, 0);
    float3 firstRrDiffAlbedo = float3(0, 0, 0);
    float3 firstRrSpecAlbedo = float3(0, 0, 0);
    float firstSpecHitDist = 0.0f;
    float firstRoughness = 1.0f;
    float3 firstNormal = float3(0, 0, 0);
    float firstLinDepth = 0.0f;
    float firstNdcDepth = 0.0f;   // Reversed-Z [1=near, 0=far] HW NDC depth for DLSS / DLSS-RR / Direct RTX DLSS-FG
    float firstCompDepth = 3.0f;  // Composite depth sentinel: [0..1] = geom hit, 2.0 = visible sky, 3.0 = miss/non-RTX
    float2 firstMotionVec = float2(0.0f, 0.0f);
    float hitAlpha = 0.0f;

    // Per-pixel seed for secondary bounces & dispersion
    uint pxSeed = pcgHash(tid.x * 1664525u ^ (tid.y * 1013904223u + 374761393u));

    uint spp = max(gSppThisFrame, 1u);

    for (uint s = 0u; s < spp; ++s) {
        uint sampleNum = gSampleIndex + s;
        // Spatiotemporal sequence advances on every moving/playback frame (gTemporalSeed) AND progressive sample!
        uint sampleSeq = gTemporalSeed + sampleNum;
        uint rng = pcgHash(tid.x + tid.y * 1973u + sampleSeq * 9277u + 17u);
        float sampleAlpha = 0.0f;
        float3 sampleAlbedo = float3(0, 0, 0);
        float3 sampleNormal = float3(0, 0, 0);

        // Spatiotemporal Blue Noise (IGN + R2 QMC) for primary sky, area lights, DOF, BSDF & volumetric fog!
        float2 qmcSkyXi   = ignBlue2D(tid.xy, sampleSeq, 0u);
        float2 qmcAreaXi  = ignBlue2D(tid.xy, sampleSeq, 1u);
        float2 qmcDofXi   = ignBlue2D(tid.xy, sampleSeq, 2u);
        float  qmcBsdfU   = ignBlue1D(tid.xy, sampleSeq, 3u);
        float2 qmcBsdfXi  = ignBlue2D(tid.xy, sampleSeq, 4u);
        float  qmcVolU    = ignBlue1D(tid.xy, sampleSeq, 5u);
        float  qmcVolPick = ignBlue1D(tid.xy, sampleSeq, 6u);

        // Subpixel jitter: exact Halton(2,3) jitter for DLSS temporal super-resolution on 1-spp interactive frames,
        // or R2 quasi-Monte Carlo subpixel jitter for multi-sample progressive AA.
        float2 jitter;
        if (gUseDlss != 0u && sampleNum == 0u && spp == 1u) {
            jitter = float2(0.5f, 0.5f) + gJitterOffset;
        } else if (sampleNum == 0u) {
            jitter = float2(0.5f, 0.5f);
        } else {
            jitter = frac(float2(0.5f, 0.5f) + float(sampleNum + 1u) * float2(0.7548776662f, 0.5698402910f) + (rand2(rng) - 0.5f) * 0.15f);
        }
        float2 uvScreen = (float2(tid.xy) + jitter) / float2(gWidth, gHeight);
        // NDC: x in [-1,1], y in [-1,1] (bottom-up to match OpenGL glTexSubImage2D directly!)
        float2 ndc = float2(uvScreen.x * 2.0f - 1.0f, uvScreen.y * 2.0f - 1.0f);

        // Camera-relative unprojection at NDC z = -1.0 (near plane) and z = 0.0 (mid-depth, w ~= 0.5/near):
        // gInvViewProj has camera translation stripped in FP64 (inv(proj) * camRotScale), preventing catastrophic
        // FP32 cancellation when Maya's default persp nearClipPlane=0.1 scales large world camPos by 1/near = 10x!
        float4 pNear = mul(gInvViewProj, float4(ndc, -1.0f, 1.0f));
        float4 pMid  = mul(gInvViewProj, float4(ndc,  0.0f, 1.0f));
        pNear.xyz /= pNear.w;
        pMid.xyz  /= pMid.w;

        float3 rayOrig = pNear.xyz + gCamRayOrigin;
        float3 rayDir = normalize(pMid.xyz - pNear.xyz);

        // Physical Thin-Lens Depth of Field (flat-field focus plane matching Arnold persp_camera)
        if (dofActive) {
            float cosPin = dot(rayDir, gCamFwd);
            if (cosPin > 1e-4f) {
                float2 lensXY = sampleThinLensAperture(qmcDofXi, gDofBlades, gDofRotation, gDofCurvature, gDofAspectRatio) * gDofApertureRadius;
                float3 focusPt = gCamPos + rayDir * (gDofFocusDist / cosPin);
                float3 lensOrig = gCamPos + gCamRight * lensXY.x + gCamUp * lensXY.y;
                float3 dofDir = normalize(focusPt - lensOrig);
                float cosDof = max(dot(dofDir, gCamFwd), 1e-4f);
                rayOrig = lensOrig + dofDir * (max(gCamNear, 1e-4f) / cosDof);
                rayDir = dofDir;
            }
        }

        float3 radDiff = float3(0, 0, 0);
        float3 radSpec = float3(0, 0, 0);
        float3 throughput = float3(1, 1, 1);
        float prevBsdfPdf = -1.0f;
        bool prevSampledSpec = false;
        uint prevObjId = 0u;
        float3 prevN = float3(0, 1, 0);
        bool pathIsPrimarySpec = false;
        float primaryRough = 1.0f;
        uint diffDepth = 0u;
        uint specDepth = 0u;
        uint transDepth = 0u;
        uint volDepth = 0u;

        // Interior dielectric medium state (Glass / Honey / Jade)
        bool inMedium = false;
        bool pureTransPath = true;
        bool passGuideThrough = false;
        float rayLambda = 0.0f;
        float medIor = 1.0f;
        float medDepth = 0.0f;
        float3 medSigmaA = float3(0, 0, 0);
        float3 medSigmaS = float3(0, 0, 0);
        float medAniso = 0.0f;

        float3 camRayOrig = rayOrig;
        uint bounce = 0u;
        bool justCrossedVol = false;
        bool inVolMesh = false;
        uint volMeshMatId = 0u;
        uint volCrossings = 0u;
        bool didAtmoVol = false;
        bool crossedPrimaryVolMesh = false;
        float4 sampleVolFog = float4(0.0f, 0.0f, 0.0f, 1.0f);
        bool sampleDidVolFog = false;
        float3 toonColorAccum = float3(0.0f, 0.0f, 0.0f);
        float toonTransRemain = 1.0f;
        float3 foldedToonColor = float3(0.0f, 0.0f, 0.0f);
        float foldedToonTrans = 1.0f;
        bool hasToonDepth = false;
        bool sampleWasPureToon = false;
        bool toonUsedStochasticLight = false;
        uint toonTransLayers = 0u;
        const uint maxToonTransLayers = ((gSceneFlags & 2u) != 0u) ? 4u : 8u;
        if ((gSceneFlags & 8u) != 0u) {
            inVolMesh = detectInitialMeshVolume(rayOrig, volMeshMatId);
        }

        for (uint pathIter = 0u; pathIter < gMaxBounces + 10u; ++pathIter) {
            if (pathIter > 0u && !justCrossedVol) {
                ++bounce;
                if (bounce >= gMaxBounces) break;
            }
            justCrossedVol = false;

            // 0x01=Camera/Primary, 0x02=Shadow (traceShadowTransmittanceRGB), 0x04=Secondary GI/Reflection/Transmission
            uint mask = (bounce == 0u) ? 0x01u : 0x04u;
            SurfaceHit hit = traceClosest(rayOrig, rayDir, mask, rng);

            // Real-time Arnold aiStandardVolume mesh volume integration along [rayOrig, hit]
            if (inVolMesh) {
                if (bounce == 0u) crossedPrimaryVolMesh = true;
                float volSegLen = hit.valid ? hit.t : 200000.0f;
                if (pathIsPrimarySpec) {
                    integrateMeshVolumeSegment(rayOrig, rayDir, volSegLen, gMaterials[volMeshMatId & 0xFFFFu], volMeshMatId, bounce, qmcVolU, rng, throughput, radSpec, hitAlpha, sampleAlpha);
                } else {
                    integrateMeshVolumeSegment(rayOrig, rayDir, volSegLen, gMaterials[volMeshMatId & 0xFFFFu], volMeshMatId, bounce, qmcVolU, rng, throughput, radDiff, hitAlpha, sampleAlpha);
                }
            }

            // Crossing an aiStandardVolume mesh boundary (flags bit 7 = 128u): enter/exit volume seamlessly with zero solid wall!
            if (hit.valid && ((gMaterials[hit.matId].flags & 128u) != 0u)) {
                if (hit.frontFace) {
                    inVolMesh = true;
                    bool castsShd = probeVolMeshCastsShadow(hit.pos - rayDir * 0.1f, rayDir, 0.2f);
                    volMeshMatId = hit.matId | (castsShd ? 0x80000000u : 0u);
                } else {
                    inVolMesh = false;
                }
                if (volCrossings < 8u) {
                    ++volCrossings;
                    rayOrig = hit.pos + rayDir * (hit.frontFace ? 1e-3f : 1e-4f);
                    justCrossedVol = true;
                    continue;
                }
                break;
            }

            // Real-time Atmospheric Volumetric Fog along primary camera ray [0, hitDistFromCam] (covers Arnold + Toon + Sky!)
            if (!didAtmoVol && bounce == 0u && gVolFogMode != 0u) {
                didAtmoVol = true;
                float tVolGeom = hit.valid ? length(hit.pos - camRayOrig) : ((gVolFogMode == 1u) ? 1e6f : max(gVolFogMaxDist, 1.0f));
                if (s == 0u) {
                    firstLinDepth = tVolGeom;
                }
                sampleVolFog = evalAtmosphericVolume(camRayOrig, rayDir, tVolGeom, hit.valid, qmcVolU, qmcVolPick, rng);
                sampleDidVolFog = true;
            }

            // Effective indirect firefly clamp (preserves crisp mirror reflections on rough < 0.04 while
            // eliminating glossy white speckle fireflies on rough >= 0.04 during orbit/playback!)
            float baseIndClamp = ((gSceneFlags & 2u) != 0u) ? 6.0f : 10.0f;
            float effClamp = (pathIsPrimarySpec && primaryRough < 0.04f) ? 35.0f : min(gIndirectClamp, baseIndClamp);

            // Interior homogeneous medium tracking: Beer-Lambert absorption & volume scattering (e.g. Honey!)
            if (inMedium && hit.valid && medDepth > 1e-5f) {
                float3 sigmaT = medSigmaA + medSigmaS;
                if (any(medSigmaS > 1e-5f)) {
                    float3 wCh = abs(throughput * max(medSigmaS, float3(1e-4f, 1e-4f, 1e-4f)));
                    float wSum = wCh.r + wCh.g + wCh.b;
                    wCh = (wSum > 1e-8f) ? (wCh / wSum) : float3(1.0f / 3.0f, 1.0f / 3.0f, 1.0f / 3.0f);
                    float uCh = rand01(rng);
                    float sigPick = (uCh < wCh.r) ? sigmaT.r : ((uCh < wCh.r + wCh.g) ? sigmaT.g : sigmaT.b);
                    float tScat = -log(max(1.0f - rand01(rng), 1e-6f)) / max(sigPick, 1e-4f);
                    if (tScat < hit.t) {
                        float3 scatPos = rayOrig + rayDir * tScat;
                        float3 tr = exp(-sigmaT * tScat);
                        float3 sigTr = sigmaT * tr;
                        float pdfScat = max(dot(wCh, sigTr), 1e-8f);
                        throughput *= (medSigmaS * tr) / pdfScat;
                        float tpPeak = max(throughput.r, max(throughput.g, throughput.b));
                        if (tpPeak > 8.0f) throughput *= 8.0f / tpPeak;

                        // Direct NEE from volume scatter event through transmissive shell (single-scatter!)
                        float3 volDirect = evalVolumeDirectLights(scatPos, rayDir, medAniso, rng);
                        float3 volContrib = throughput * volDirect;
                        if (effClamp > 0.0f) {
                            float pk = max(volContrib.r, max(volContrib.g, volContrib.b));
                            if (pk > effClamp) volContrib *= effClamp / pk;
                        }
                        if (pathIsPrimarySpec) radSpec += volContrib;
                        else radDiff += volContrib;

                        // Honor Arnold GI_volume_depth (0 = single-scatter only -> prevents neon glow & sky double-count!)
                        if (volDepth >= gMaxVolumeDepth || transDepth >= gMaxTransDepth) break;
                        volDepth++;
                        transDepth++;
                        float3 nextVolDir = sampleHenyeyGreenstein(rayDir, medAniso, rand2(rng));
                        prevBsdfPdf = evalHenyeyGreenstein(dot(rayDir, nextVolDir), medAniso);
                        prevSampledSpec = false;
                        rayOrig = scatPos;
                        rayDir = nextVolDir;
                        continue;
                    } else {
                        float3 tr = exp(-sigmaT * hit.t);
                        float pdfPass = max(dot(wCh, tr), 1e-8f);
                        throughput *= tr / pdfPass;
                    }
                } else {
                    throughput *= exp(-medSigmaA * hit.t);
                }
            }

            // BSDF-sampled bounce rays can hit quad area lights (exact MIS -> razor-sharp glossy/refractive reflections!)
            if (bounce > 0u && !inMedium) {
                float tMaxArea = hit.valid ? hit.t : 1e20f;
                float3 areaHit = evalAreaLightRayHits(rayOrig, rayDir, tMaxArea, prevBsdfPdf, prevSampledSpec, (bounce == 1u), prevObjId, prevN);
                if (any(areaHit > 0.0f)) {
                    float3 areaContrib = throughput * areaHit;
                    if (effClamp > 0.0f) {
                        float peak = max(areaContrib.r, max(areaContrib.g, areaContrib.b));
                        if (peak > effClamp) areaContrib *= effClamp / peak;
                    }
                    if (pathIsPrimarySpec) radSpec += areaContrib;
                    else radDiff += areaContrib;
                }
            }

            // The light sample tests shadow visibility (0x02), while the
            // complementary BSDF ray uses 0x04. A no-shadow backdrop may
            // contribute its own reflection AND leave the dome light visible.
            // Test real blockers behind it without terminating the surface path.
            if (bounce > 0u && gSkyIntensity > 0.0f && (gSkyCameraVis & 2u) != 0u &&
                    (!hit.valid || (hit.valid == 2u && prevBsdfPdf >= 0.0f && !inMedium))) {
                float skyLobe = prevSampledSpec ? gSkySpecScale : gSkyDiffScale;
                if (skyLobe > 1e-5f) {
                    float skyPdf;
                    float3 skyRad = evalSkyRadiance(rayDir, skyPdf) * skyLobe;
                    float w = (prevBsdfPdf < 0.0f) ? 1.0f : misWeight(prevBsdfPdf, skyPdf);
                    float3 contrib = throughput * skyRad * w;
                    if (hit.valid == 2u) {
                        contrib *= traceShadowTransmittanceRGB(rayOrig, rayDir, 1e15f, inVolMesh, volMeshMatId);
                    }
                    if (effClamp > 0.0f) {
                        float peak = max(contrib.r, max(contrib.g, contrib.b));
                        if (peak > effClamp) contrib *= effClamp / peak;
                    }
                    if (pathIsPrimarySpec) radSpec += contrib;
                    else radDiff += contrib;
                }
            }

            if (!hit.valid) {
                if (bounce == 1u && s == 0u && pathIsPrimarySpec) {
                    firstSpecHitDist = 1000.0f;
                }
                if (bounce == 0u && s == 0u && gUseDlss != 0u) {
                    float3 farPos = rayOrig + rayDir * 10000.0f;
                    float4 curClip = mul(gViewProj, float4(farPos, 1.0f));
                    firstMotionVec = computeScreenMotionVec(curClip, farPos);
                }
                bool visibleSkyHit = false;
                if (gSkyIntensity > 0.0f) {
                    if (bounce == 0u) {
                        if ((gSkyCameraVis & 1u) != 0u) {
                            visibleSkyHit = true;
                            float skyPdf;
                            float3 skyCol = evalSkyRadiance(rayDir, skyPdf);
                            if (toonTransRemain < 0.999f) {
                                radDiff = toonColorAccum + toonTransRemain * skyCol;
                                toonTransRemain = 1.0f;
                            } else {
                                radDiff += throughput * skyCol;
                            }
                            hitAlpha = 1.0f;
                            sampleAlpha = 1.0f;
                            if (dofActive) {
                                sampleAlbedo = max(skyCol, float3(0.05f, 0.05f, 0.05f));
                                sampleNormal = -rayDir;
                            }
                            if (s == 0u && !hasToonDepth) {
                                firstNdcDepth = 0.0f;  // Reversed-Z far-plane depth (0=far) for DLSS / DLSS-RR
                                firstCompDepth = 2.0f; // Unambiguous visible SkyDome sentinel (never collides with distant geometry!)
                                firstAlbedo = max(skyCol, float3(0.05f, 0.05f, 0.05f));
                                firstRrDiffAlbedo = saturate(skyCol);
                                firstRrSpecAlbedo = float3(0.0f, 0.0f, 0.0f);
                                firstNormal = -rayDir;
                                firstRoughness = 1.0f;
                            }
                        }
                    }
                }
                // Volume Box (aiStandardVolume) over empty viewport background or non-RTX (aiToon/Lambert) mesh:
                // Route premultiplied volumetric scatter + Beer-Lambert transmittance into gAccumVolFog -> RtxVolFogPass
                // so it blends smoothly across empty background & aiToon regardless of DLSS-RR / DLSS / OIDN / Denoise mode!
                if (bounce == 0u && !visibleSkyHit && crossedPrimaryVolMesh) {
                    float mTr = saturate(luminance(throughput));
                    float3 combRad = max(radDiff, float3(0.0f, 0.0f, 0.0f)) + throughput * sampleVolFog.rgb;
                    float combTr = mTr * sampleVolFog.a;
                    sampleVolFog = float4(combRad, combTr);
                    sampleDidVolFog = true;
                    if (s == 0u && gVolFogMode == 0u) {
                        firstLinDepth = 1e5f;
                    }
                    radDiff = float3(0.0f, 0.0f, 0.0f);
                    radSpec = float3(0.0f, 0.0f, 0.0f);
                    hitAlpha = 0.0f;
                    sampleAlpha = 0.0f;
                }
                if (bounce == 0u && !visibleSkyHit && toonTransRemain < 0.999f) {
                    float ta = saturate(1.0f - toonTransRemain);
                    radDiff = toonColorAccum;
                    radSpec = float3(0.0f, 0.0f, 0.0f);
                    hitAlpha = max(hitAlpha, ta);
                    sampleAlpha = max(sampleAlpha, ta);
                    if (s == 0u) {
                        firstAlbedo = max(toonColorAccum, float3(0.05f, 0.05f, 0.05f));
                        firstRoughness = 1.0f;
                    }
                    toonTransRemain = 1.0f;
                    sampleWasPureToon = true;
                }
                break;
            }

            if (bounce == 1u && s == 0u && pathIsPrimarySpec) {
                firstSpecHitDist = hit.t;
            }

            RtxMaterial mat = gMaterials[hit.matId];

            // Arnold aiMeshLight / mesh_light emissive surface (flags bit 9 = 512u):
            //   - bounce == 0 (camera ray, mask 0x01 only when lightVisible=True): glowing light surface!
            //   - bounce > 0  (glossy/mirror/glass/GI ray, mask 0x04): exact MIS contribution with zero double counting!
            if ((mat.flags & 512u) != 0u) {
                uint mlIdx = (uint)(mat.pad2 + 0.5f);
                if (mlIdx < gLightCount) {
                    RtxLight lt = gLights[mlIdx];
                    float3 texCol = (lt.goboTexIdx >= 0) ? max(sampleMatTex(lt.goboTexIdx, hit.uv).rgb, float3(0.0f, 0.0f, 0.0f)) : float3(1.0f, 1.0f, 1.0f);
                    float totalArea = max(lt.extra.w, 1e-4f);
                    bool isNorm = ((lt.flags & 4u) != 0u);
                    float3 Le = lt.colorInt * texCol / (isNorm ? totalArea : 1.0f);
                    if (bounce == 0u) {
                        float3 surfCol = hit.frontFace ? Le : float3(0.0f, 0.0f, 0.0f);
                        if (toonTransRemain < 0.999f) {
                            radDiff = toonColorAccum + toonTransRemain * surfCol;
                            toonTransRemain = 1.0f;
                        } else {
                            radDiff += throughput * surfCol;
                        }
                        hitAlpha = 1.0f;
                        sampleAlpha = 1.0f;
                        primaryRough = 1.0f;
                        if (dofActive) {
                            sampleAlbedo = max(surfCol, float3(0.05f, 0.05f, 0.05f));
                            if (!hasToonDepth) sampleNormal = hit.shadN;
                        }
                        if (s == 0u && !hasToonDepth) {
                            float4 clipP = mul(gViewProj, float4(hit.pos, 1.0f));
                            float rawNdcDepth = saturate((clipP.z / max(clipP.w, 1e-6f)) * 0.5f + 0.5f);
                            firstNdcDepth = computeReversedNdcDepth(hit.pos, clipP);
                            firstCompDepth = rawNdcDepth;
                            firstLinDepth = hit.t;
                            firstNormal = hit.shadN;
                            firstAlbedo = max(surfCol, float3(0.05f, 0.05f, 0.05f));
                            firstRrDiffAlbedo = saturate(surfCol);
                            firstRrSpecAlbedo = float3(0.0f, 0.0f, 0.0f);
                            firstRoughness = 1.0f;
                            if (gUseDlss != 0u) {
                                firstMotionVec = computeScreenMotionVec(clipP, hit.prevPos);
                            }
                        }
                    } else if (!hit.frontFace) {
                        // Single-sided Arnold mesh light back-face is transparent to secondary GI/reflection rays
                        // (e.g. inner bulb inside a lamp cylinder seeing the reflector wall behind the mesh light!).
                        if (volCrossings < 8u) {
                            ++volCrossings;
                            rayOrig = hit.pos + rayDir * 1e-3f;
                            justCrossedVol = true;
                            continue;
                        }
                    } else if (isLightLinked(prevObjId, mlIdx)) {
                        float lobeScale = prevSampledSpec
                            ? (((lt.flags & 2u) != 0u) ? lt.specScale : 0.0f)
                            : (((lt.flags & 1u) != 0u) ? lt.diffScale : 0.0f);
                        float indScale = (bounce == 1u) ? 1.0f : lt.indirectScale;
                        if (lobeScale > 1e-5f && indScale > 1e-5f) {
                            float dec = evalLightDecay(lt.decay, hit.t);
                            float blk = (gLightBlockerCount != 0u && (lt.blockerMaskLo != 0u || lt.blockerMaskHi != 0u))
                                ? evalLightBlockers(lt, rayOrig, hit.pos) : 1.0f;
                            if (dec > 1e-5f && blk > 1e-5f) {
                                float cosL = max(dot(-rayDir, hit.geomN), 1e-5f);
                                uint maxEval = (bounce == 1u)
                                    ? (((gSceneFlags & 2u) != 0u) ? 4u : ((gSppThisFrame >= 4u) ? 6u : 8u))
                                    : 2u;
                                float pickInv = 1.0f;
                                if (gLightCount > maxEval) {
                                    float wMl = evalLightImportanceW(lt, rayOrig, prevN, bounce == 1u);
                                    if (bounce == 1u) {
                                        uint nHigher = 0u;
                                        float wSumRest = 0.0f;
                                        [loop]
                                        for (uint li = 0u; li < gLightCount; ++li) {
                                            if (li == mlIdx || !isLightLinked(prevObjId, li)) continue;
                                            float wj = evalLightImportanceW(gLights[li], rayOrig, prevN, true);
                                            if (wj > wMl) ++nHigher;
                                            else wSumRest += wj;
                                        }
                                        pickInv = (nHigher < 4u) ? 1.0f : saturate(2.0f * wMl / max(wSumRest + wMl, 1e-8f));
                                    } else {
                                        float wSumAll = wMl;
                                        [loop]
                                        for (uint li = 0u; li < gLightCount; ++li) {
                                            if (li == mlIdx || !isLightLinked(prevObjId, li)) continue;
                                            wSumAll += evalLightImportanceW(gLights[li], rayOrig, prevN, false);
                                        }
                                        pickInv = saturate(wMl / max(wSumAll, 1e-8f));
                                    }
                                }
                                float lightPdf = (hit.t * hit.t / max(totalArea * cosL, 1e-8f)) * pickInv;
                                float wMis = (prevBsdfPdf < 0.0f) ? 1.0f : misWeight(prevBsdfPdf, lightPdf);
                                float3 contrib = throughput * Le * (lobeScale * indScale * dec * blk * wMis);
                                // On bounce == 1 (direct BSDF hit on emissive mesh light), allow full direct HDR range
                                // matching NEE (dPeak clamp 25.0) instead of aggressive indirect clamp!
                                float mlClamp = (bounce == 1u) ? (prevSampledSpec ? 50.0f : 25.0f) : effClamp;
                                if (mlClamp > 0.0f) {
                                    float peak = max(contrib.r, max(contrib.g, contrib.b));
                                    if (peak > mlClamp) contrib *= mlClamp / peak;
                                }
                                if (pathIsPrimarySpec) radSpec += contrib;
                                else radDiff += contrib;
                            }
                        }
                    }
                }
                break;
            }

            // Unified DX12 primary-ray shading for aiToon / layered aiLayerRgba / Lambert / surfaceShader
            // (eliminates VP2 BaseNonToonPass + ToonSinglePass + MultiShaderToonPass + ShadowDepthPass!)
            if (bounce == 0u && ((mat.flags & 256u) != 0u)) {
                RtxToonData td = gToonData[hit.matId];
                float hitDistFromCam = length(hit.pos - camRayOrig);
                bool toonStochastic = false;
                float4 oBase = float4(0.0f, 0.0f, 0.0f, -1.0f);
                float4 oNR = float4(0.0f, 0.0f, 0.0f, 0.0f);
                float4 oEM = float4(0.0f, 0.0f, 0.0f, 0.0f);
                uint oBindFlags = 0u;
                if (((gSceneFlags & 128u) != 0u) && mat.oslBindingIdx >= 0) {
                    oBase = gOslBaseLit[tid.xy];
                    if (oBase.a >= 0.0f) {
                        oNR = gOslNormRough[tid.xy];
                        oEM = gOslEmitMetal[tid.xy];
                        oBindFlags = gOslBindings[mat.oslBindingIdx].flags;
                    }
                }
                RtxMaterial toonMat = mat;
                float3 toonN = hit.shadN;
                if (oBase.a >= 0.0f && ((oBindFlags & 4u) != 0u)) {
                    // Pre-toon OSL brush inputs (e.g. aiToon.baseColor / normalCamera / specularRoughness driven by BS_Dabs!)
                    toonMat.baseColor = oBase.rgb;
                    toonMat.baseTexIdx = -1;
                    toonMat.specRoughness = saturate(oNR.a);
                    if (dot(oNR.xyz, oNR.xyz) > 0.25f) {
                        toonN = normalize(oNR.xyz);
                    }
                }
                float4 toonRes = evalToonSurface(toonMat, td, hit.pos, toonN, hit.geomN, hit.uv, hit.uv1, -rayDir, hitDistFromCam, hit.objId, rng, toonStochastic);
                if (oBase.a >= 0.0f) {
                    if ((oBindFlags & 8u) != 0u) {
                        // Post-toon OSL brush modulation (e.g. aiMatte -> aiLayerRgba / aiToon wrapped by BS_Dabs!)
                        toonRes.rgb *= oBase.rgb;
                    }
                    bool oslSkipShadow = (oBase.a >= 1.5f);
                    float litScale = saturate(oslSkipShadow ? (oBase.a - 2.0f) : oBase.a);
                    toonRes.rgb = toonRes.rgb * litScale + oEM.rgb;
                }
                if (toonStochastic) {
                    toonUsedStochasticLight = true;
                }
                if (toonRes.a < 0.004f) {
                    if (toonTransLayers < maxToonTransLayers + 2u) {
                        ++toonTransLayers;
                        rayOrig = hit.pos + rayDir * max(1e-3f, hitDistFromCam * 1e-4f);
                        justCrossedVol = true;
                        continue;
                    }
                    break;
                }
                if (!hasToonDepth && (toonRes.a >= 0.35f || toonTransRemain < 0.5f)) {
                    hasToonDepth = true;
                    if (s == 0u) {
                        firstNormal = hit.shadN;
                        firstLinDepth = hitDistFromCam;
                        float4 clipP = mul(gViewProj, float4(hit.pos, 1.0f));
                        float rawNdcDepth = saturate((clipP.z / max(clipP.w, 1e-6f)) * 0.5f + 0.5f);
                        firstNdcDepth = computeReversedNdcDepth(hit.pos, clipP);
                        firstCompDepth = rawNdcDepth;
                        if (gUseDlss != 0u) {
                            firstMotionVec = computeScreenMotionVec(clipP, hit.prevPos);
                        }
                    }
                }
                toonColorAccum += toonTransRemain * toonRes.a * toonRes.rgb;
                toonTransRemain *= (1.0f - toonRes.a);
                if (toonTransRemain > 0.01f && toonTransLayers < maxToonTransLayers) {
                    ++toonTransLayers;
                    rayOrig = hit.pos + rayDir * max(1e-3f, hitDistFromCam * 1e-4f);
                    justCrossedVol = true;
                    continue;
                }
                // Fully opaque (or saturated alpha stack): output crisp noise-free toon pixel & stop immediately!
                float finalToonA = saturate(1.0f - toonTransRemain);
                hitAlpha = max(hitAlpha, finalToonA);
                sampleAlpha = finalToonA;
                radDiff = toonColorAccum;
                radSpec = float3(0.0f, 0.0f, 0.0f);
                if (s == 0u) {
                    firstAlbedo = max(toonColorAccum, float3(0.05f, 0.05f, 0.05f));
                    firstRoughness = 1.0f;
                    firstRrDiffAlbedo = saturate(toonColorAccum);
                    firstRrSpecAlbedo = float3(0.0f, 0.0f, 0.0f);
                }
                toonTransRemain = 1.0f; // already folded into radDiff
                sampleWasPureToon = true;
                break;
            }

            if (bounce == 0u && toonTransRemain < 0.999f) {
                foldedToonColor = toonColorAccum;
                foldedToonTrans = toonTransRemain;
                radDiff += toonColorAccum;
                throughput *= toonTransRemain;
                toonTransRemain = 1.0f;
            }

            float hitFacingRatio = saturate(abs(dot(hit.shadN, -rayDir)));
            EvalMat em = evaluateMaterial(mat, hit.pos, hit.shadN, hit.frontFace, hit.uv, hit.uv1, hitFacingRatio, hit, rayDir, rng);
            if (bounce == 0u && ((gSceneFlags & 128u) != 0u) && mat.oslBindingIdx >= 0) {
                float4 oBase = gOslBaseLit[tid.xy];
                if (oBase.a >= 0.0f) {
                    float4 oNR = gOslNormRough[tid.xy];
                    float4 oEM = gOslEmitMetal[tid.xy];
                    uint oBindFlags = gOslBindings[mat.oslBindingIdx].flags;
                    bool oslSkipShadow = (oBase.a >= 1.5f);
                    float litScale = saturate(oslSkipShadow ? (oBase.a - 2.0f) : oBase.a);
                    em.skipDirectShadow = oslSkipShadow;
                    if ((oBindFlags & 32u) != 0u) {
                        em.baseCol = oBase.rgb;
                        em.metalness = saturate(oEM.a);
                        em.diffAlbedo = em.baseCol * mat.baseWeight * litScale;
                        em.rough = saturate(oNR.a);
                        em.alpha = max(em.rough * em.rough, 0.002f);
                        if (dot(oNR.xyz, oNR.xyz) > 0.25f) {
                            hit.shadN = normalize(oNR.xyz);
                        }
                    } else {
                        em.diffAlbedo *= litScale;
                    }
                    em.specWeight *= litScale;
                    em.coatWeight *= litScale;
                    if ((oBindFlags & 16u) != 0u) {
                        em.emission = oEM.rgb;
                    } else {
                        em.emission = em.emission * litScale + oEM.rgb;
                    }
                }
            }

            // Exiting a transmissive dielectric back-face (refract out to air OR Total Internal Reflection!)
            if (inMedium && !hit.frontFace && em.transmission > 0.01f) {
                if (transDepth >= gMaxTransDepth) break;
                transDepth++;
                float3 V = -rayDir;
                float3 N = hit.shadN;
                if (dot(N, V) < 0.0f) N = hit.geomN;
                float3 T, B;
                buildOrthonormalBasis(N, T, B);
                float ndotv = max(dot(N, V), 1e-4f);
                float3 Vlocal = float3(dot(V, T), dot(V, B), ndotv);
                // Keep exit microfacet normal well-aligned on high-IOR rough dielectrics (e.g. Jade IOR=2.418)
                // so entry-scattered rays exit cleanly instead of getting artificially trapped in TIR!
                float exitAlpha = min(em.transAlpha, 0.012f);
                float3 Hlocal = sampleGGXVNDF(Vlocal, exitAlpha, rand2(rng));
                float3 H = normalize(T * Hlocal.x + B * Hlocal.y + N * Hlocal.z);
                float vdoth = max(dot(V, H), 1e-4f);
                float etaI = (medIor > 1.001f) ? medIor : em.specIOR;
                float F = fresnelDielectric(vdoth, etaI, 1.0f);
                float3 refrOut = refract(-V, H, etaI);
                if (dot(refrOut, refrOut) < 1e-6f) {
                    // Try exact macro-normal N before declaring Total Internal Reflection
                    float Fmac = fresnelDielectric(ndotv, etaI, 1.0f);
                    float3 refrMac = refract(-V, N, etaI);
                    if (dot(refrMac, refrMac) >= 1e-6f && rand01(rng) >= Fmac) {
                        refrOut = refrMac;
                        F = 0.0f;
                    }
                }
                if (rand01(rng) < F || dot(refrOut, refrOut) < 1e-6f) {
                    // Internal Fresnel / Total Internal Reflection (stays strictly inside geometric hemisphere!)
                    float3 reflDir = normalize(reflect(-V, H));
                    float rn = dot(reflDir, hit.geomN);
                    if (rn < 0.01f) reflDir = normalize(reflDir + hit.geomN * (0.02f - rn));
                    rayOrig = hit.pos + hit.geomN * 2e-3f;
                    rayDir = reflDir;
                    prevBsdfPdf = -1.0f;
                    prevSampledSpec = true;
                } else {
                    // Refract cleanly out into air (keep strictly outside geometric hemisphere on curved spheres!)
                    float3 exitDir = normalize(refrOut);
                    float en = dot(exitDir, -hit.geomN);
                    if (en < 0.01f) exitDir = normalize(exitDir - hit.geomN * (0.02f - en));
                    rayOrig = hit.pos - hit.geomN * 2e-3f;
                    rayDir = exitDir;
                    inMedium = false;
                    medIor = 1.0f;
                    medDepth = 0.0f;
                    medSigmaA = float3(0, 0, 0);
                    medSigmaS = float3(0, 0, 0);
                    prevBsdfPdf = -1.0f;
                    prevSampledSpec = (em.transAlpha < 0.04f);
                }
                continue;
            }
            // Grazing smooth-normal skim onto an adjacent front-face triangle while already inside a dielectric
            if (inMedium && hit.frontFace && em.transmission > 0.01f && !em.thinWalled) {
                rayOrig = hit.pos - hit.geomN * 2e-3f;
                continue;
            }

            bool skipGuideThisHit = (passGuideThrough && bounce > 0u && em.transmission > 0.35f &&
                                     (em.thinWalled || em.specIOR <= 1.001f || em.transAlpha < 0.04f));
            if (bounce == 0u || (passGuideThrough && s == 0u && !skipGuideThisHit)) {
                if (bounce == 0u && gOnlyArnoldPrimary != 0u && ((mat.flags & 2u) == 0u)) {
                    if (foldedToonTrans < 0.999f) {
                        float ta = saturate(1.0f - foldedToonTrans);
                        hitAlpha = max(hitAlpha, ta);
                        sampleAlpha = max(sampleAlpha, ta);
                        if (s == 0u) {
                            firstAlbedo = max(foldedToonColor, float3(0.05f, 0.05f, 0.05f));
                            firstRrDiffAlbedo = saturate(foldedToonColor);
                            firstRrSpecAlbedo = float3(0.0f, 0.0f, 0.0f);
                            firstRoughness = 1.0f;
                        }
                    }
                    break;
                }
                if (bounce == 0u) {
                    hitAlpha = 1.0f;
                    sampleAlpha = 1.0f;
                    primaryRough = em.unlit ? 1.0f : em.rough;
                    if (dofActive) {
                        float3 guideAlbDof = em.diffAlbedo + em.sssCol * em.sssWeight + em.transColor * em.transmission;
                        if (em.metalness > 0.5f) guideAlbDof = lerp(guideAlbDof, em.baseCol, em.metalness);
                        float3 baseDofAlb = em.unlit ? em.emission : guideAlbDof;
                        sampleAlbedo = max(foldedToonColor + baseDofAlb * foldedToonTrans, float3(0.05f, 0.05f, 0.05f));
                        if (!hasToonDepth) sampleNormal = hit.shadN;
                    }
                }
                // Preserve sharp refracted details (e.g. lantern bulbs / plastic wrap / outdoor views) through clear glass/plastic
                float guideRough = ((em.transmission > 0.25f && em.specIOR <= 1.001f) || (em.transmission > 0.35f && em.transAlpha < 0.04f))
                    ? min(primaryRough, 0.01f) : (em.unlit ? 1.0f : em.rough);
                if (s == 0u) {
                    // Effective surface guide albedo for OIDN / A-Trous / DLSS-RR (includes SSS, Transmission & front toon alpha!)
                    float3 guideAlb = em.diffAlbedo + em.sssCol * em.sssWeight + em.transColor * em.transmission;
                    if (em.metalness > 0.5f) guideAlb = lerp(guideAlb, em.baseCol, em.metalness);
                    float3 pbrAlb = em.unlit ? em.emission : guideAlb;
                    firstAlbedo = max(foldedToonColor + pbrAlb * foldedToonTrans, float3(0.05f, 0.05f, 0.05f));
                    firstRoughness = (foldedToonTrans < 0.999f) ? lerp(1.0f, guideRough, foldedToonTrans) : guideRough;
                    if (!hasToonDepth) {
                        firstNormal = hit.shadN;
                        if (bounce == 0u) {
                            firstLinDepth = hit.t;
                        }
                    }
                    if (em.unlit) {
                        firstRrDiffAlbedo = saturate(foldedToonColor + em.emission * foldedToonTrans);
                        firstRrSpecAlbedo = (bounce > 0u && pathIsPrimarySpec) ? saturate(em.emission * foldedToonTrans) : float3(0.0f, 0.0f, 0.0f);
                    } else {
                        float3 nRr = hit.shadN;
                        if (dot(nRr, -rayDir) < 0.0f) nRr = hit.geomN;
                        float ndotvRr = saturate(dot(nRr, -rayDir));
                        bool transGoesToSpec = (em.transmission > 0.05f && em.transAlpha < 0.04f);
                        float3 diffRaw = max((em.diffAlbedo + em.sssCol * em.sssWeight + (transGoesToSpec ? float3(0, 0, 0) : (em.transColor * em.transmission * 0.5f))) * (1.0f - em.metalness), float3(0.0f, 0.0f, 0.0f));
                        float diffPeak = max(diffRaw.r, max(diffRaw.g, diffRaw.b));
                        float3 diffBase = (diffPeak > 1.0f) ? (diffRaw / diffPeak) : diffRaw;
                        float3 specF0 = lerp(em.specColor * em.f0s, em.baseCol, em.metalness) * em.specWeight;
                        float3 specAlb = envBRDFApprox(specF0, em.rough, ndotvRr);
                        if (em.thinFilmThickness > 1e-3f) {
                            specAlb = max(specAlb, evalThinFilmAiryRGB(ndotvRr, em.thinFilmIOR, em.specIOR, em.thinFilmThickness, em.metalness, em.baseCol));
                        }
                        if (transGoesToSpec) {
                            specAlb = saturate(specAlb + em.transColor * em.transmission * (1.0f - em.metalness));
                        }
                        if (em.coatWeight > 1e-4f && em.coatIOR > 1.001f) {
                            float3 coatAlb = envBRDFApprox(em.coatCol * em.coatF0, sqrt(em.coatAlpha), ndotvRr) * em.coatWeight;
                            specAlb = saturate(specAlb * (1.0f - em.coatWeight * 0.5f) + coatAlb);
                        }
                        if (bounce > 0u && pathIsPrimarySpec) {
                            // Background surface seen through clear/thin-walled glass feeds radSpec -> match DLSS-RR spec albedo!
                            firstRrDiffAlbedo = saturate(foldedToonColor);
                            firstRrSpecAlbedo = max(specAlb, max(diffBase, float3(0.15f, 0.15f, 0.15f))) * foldedToonTrans;
                        } else {
                            firstRrDiffAlbedo = saturate(foldedToonColor + diffBase * foldedToonTrans);
                            firstRrSpecAlbedo = specAlb * foldedToonTrans;
                        }
                    }
                    if (bounce == 0u && !hasToonDepth) {
                        float4 clipP = mul(gViewProj, float4(hit.pos, 1.0f));
                        float rawNdcDepth = saturate((clipP.z / max(clipP.w, 1e-6f)) * 0.5f + 0.5f);
                        firstNdcDepth = computeReversedNdcDepth(hit.pos, clipP);
                        firstCompDepth = rawNdcDepth;
                        if (gUseDlss != 0u) {
                            firstMotionVec = computeScreenMotionVec(clipP, hit.prevPos);
                        }
                    }
                }
                passGuideThrough = false;
            }

            // Add self-emission
            if (any(em.emission > 0.0f)) {
                float3 emContrib = throughput * em.emission;
                if (bounce > 0u && effClamp > 0.0f) {
                    float peak = max(emContrib.r, max(emContrib.g, emContrib.b));
                    if (peak > effClamp) emContrib *= effClamp / peak;
                }
                if (bounce > 0u && pathIsPrimarySpec) radSpec += emContrib;
                else radDiff += emContrib;
            }
            if (em.unlit) break;

            float3 V = -rayDir;
            float3 N = hit.shadN;
            if (dot(N, V) < 0.0f) N = hit.geomN;
            float3 shadowOrig = hit.pos + hit.geomN * 2e-3f;

            // 1. Direct Analytical Lights (NEE + Quad Area MIS + Colored Transmissive Shadows)
            float3 directD, directS;
            bool canBounceDiff = ((bounce + 1u) < gMaxBounces) && (diffDepth < gMaxDiffDepth);
            bool canBounceSpec = ((bounce + 1u) < gMaxBounces) && (specDepth < gMaxSpecDepth);
            evalAnalyticalLightsSplit(em, hit.pos, hit.geomN, N, V, hit.objId, qmcAreaXi, pureTransPath, pureTransPath, canBounceDiff, canBounceSpec, inVolMesh, volMeshMatId, rng, directD, directS);
            if (bounce == 0u) {
                radDiff += throughput * directD;
                radSpec += throughput * directS;
            } else {
                float3 directTot = throughput * (directD + directS);
                if (!pureTransPath && effClamp > 0.0f) {
                    float peak = max(directTot.r, max(directTot.g, directTot.b));
                    if (peak > effClamp) directTot *= effClamp / peak;
                }
                if (pathIsPrimarySpec) radSpec += directTot;
                else radDiff += directTot;
            }

            // 2. Direct SkyDome HDRI (2D CDF Importance Sampling + R2 QMC + MIS)
            if (gSkyIntensity > 0.0f && gSkyWidth > 0u && gSkyHeight > 0u) {
                float3 skyRad;
                float skyPdf;
                float2 skyXi = (bounce == 0u) ? qmcSkyXi : rand2(rng);
                float3 Lsky = sampleSkyDirection(skyXi, skyRad, skyPdf);
                float ndotl = dot(N, Lsky);
                if (ndotl > 0.0f && skyPdf > 1e-7f) {
                    float3 specT, diffT;
                    float bsdfPdf;
                    evalBSDFSplit(em, N, V, Lsky, specT, diffT, bsdfPdf);
                    float3 fD = diffT * gSkyDiffScale;
                    float3 fS = specT * gSkySpecScale;
                    if (luminance(fD + fS) > 1e-7f) {
                        bool skyCastShd = ((gSkyCameraVis & 2u) != 0u);
                        // At the depth limit the corresponding BSDF estimator
                        // is absent. Keep the full light sample for that lobe.
                        float skyMis = skyCastShd ? misWeight(skyPdf, bsdfPdf) : 1.0f;
                        if (canBounceDiff) fD *= skyMis;
                        if (canBounceSpec) fS *= skyMis;
                        float3 vis = (skyCastShd && !em.skipDirectShadow) ? traceShadowTransmittanceRGB(shadowOrig, Lsky, 1e15f, inVolMesh, volMeshMatId) : float3(1.0f, 1.0f, 1.0f);
                        if (any(vis > 0.0f)) {
                            float3 skyScale = throughput * skyRad * vis * (ndotl / skyPdf);
                            if (bounce == 0u) {
                                radDiff += fD * skyScale;
                                radSpec += fS * skyScale;
                            } else {
                                float3 skyContrib = (fD + fS) * skyScale;
                                if (effClamp > 0.0f) {
                                    float peak = max(skyContrib.r, max(skyContrib.g, skyContrib.b));
                                    if (peak > effClamp) skyContrib *= effClamp / peak;
                                }
                                if (pathIsPrimarySpec) radSpec += skyContrib;
                                else radDiff += skyContrib;
                            }
                        }
                    }
                }
            }

            // 3. Indirect Bounce / Dielectric Refraction / 3D Hardware Random-Walk SSS
            bool canAnyBounce = (diffDepth < gMaxDiffDepth) || (specDepth < gMaxSpecDepth) ||
                                (em.transmission > 1e-4f && transDepth < gMaxTransDepth) ||
                                (em.sssWeight > 1e-4f && diffDepth <= gMaxDiffDepth);
            if (!canAnyBounce) break;

            float3 nextDir;
            float3 bsdfWeight;
            float bsdfPdf;
            uint lobeType = 0u;
            float sampledIor = em.specIOR;
            float qmcWlU = frac(0.61803399f * float(sampleSeq) + float(pcgHash(pxSeed ^ 0x9E3779B9u) & 0x00FFFFFFu) * (1.0f / 16777216.0f));
            if (!sampleBSDF(em, N, V, rng, rayLambda, qmcWlU, (bounce == 0u), qmcBsdfU, qmcBsdfXi, nextDir, bsdfWeight, bsdfPdf, lobeType, sampledIor)) break;

            if (lobeType == 3u) {
                // --- 3D Hardware Single-Channel Random-Walk SSS (Exact Arnold Chiang-Kutz-Burley 2016) ---
                // Single-channel spectral walk guarantees strictly bounded weights (<= 3.0) with ZERO MIS clamp bias
                // even across extreme 10:1 RGB mean-free-path ratios (e.g. skin/wax R=1.0, G=0.3, B=0.1)!
                throughput *= bsdfWeight;
                float3 A = clamp(em.sssCol, float3(0.001f, 0.001f, 0.001f), float3(0.992f, 0.992f, 0.992f));
                float3 sCkb = 4.09712f + 4.20863f * A - sqrt(max(9.59217f + 41.6808f * A + 17.7126f * A * A, float3(0, 0, 0)));
                float3 alphaSss = saturate(1.0f - sCkb * sCkb);
                float3 sigmaT = 1.0f / max(em.sssMfp * max(1.0f - em.sssAniso, 0.05f), float3(1e-4f, 1e-4f, 1e-4f));

                // Pick hero spectral channel proportional to throughput * subsurfaceColor * sqrt(MFP)
                float3 chW = max(abs(throughput) * A * sqrt(max(em.sssMfp, float3(1e-4f, 1e-4f, 1e-4f))), float3(1e-4f, 1e-4f, 1e-4f));
                float chSum = chW.r + chW.g + chW.b;
                chW /= chSum;
                float uCh = rand01(rng);
                uint ch = (uCh < chW.r) ? 0u : ((uCh < chW.r + chW.g) ? 1u : 2u);
                float sigC = (ch == 0u) ? sigmaT.r : ((ch == 1u) ? sigmaT.g : sigmaT.b);
                float albC = (ch == 0u) ? alphaSss.r : ((ch == 1u) ? alphaSss.g : alphaSss.b);
                float pCh  = (ch == 0u) ? chW.r : ((ch == 1u) ? chW.g : chW.b);

                float3 walkPos = hit.pos - hit.geomN * 2e-3f;
                float3 walkDir = nextDir; // cosine-sampled inward into -N
                if (dot(walkDir, -hit.geomN) <= 1e-4f) {
                    walkDir = sampleCosineHemisphere(-hit.geomN, rand2(rng));
                }
                float walkScalar = 1.0f;
                bool exited = false;
                SssBoundaryHit exitHit;
                exitHit.valid = false;
                exitHit.t = 0.0f;
                exitHit.pos = hit.pos;
                exitHit.outGeomN = hit.geomN;
                exitHit.outShadN = N;

                const uint maxSssSteps = ((gSceneFlags & 2u) != 0u) ? 16u : 64u;
                const uint sssRrStart = ((gSceneFlags & 2u) != 0u) ? 6u : 16u;
                [loop]
                for (uint wStep = 0u; wStep < maxSssSteps; ++wStep) {
                    float tScat = -log(max(1.0f - rand01(rng), 1e-6f)) / max(sigC, 1e-4f);
                    exitHit = traceSssBoundary(walkPos, walkDir, tScat, hit.objId);
                    if (exitHit.valid) {
                        exited = true;
                        break;
                    }
                    walkPos = walkPos + walkDir * tScat;
                    walkScalar *= albC;
                    walkDir = sampleHenyeyGreenstein(walkDir, em.sssAniso, rand2(rng));
                    if (wStep >= sssRrStart) {
                        float pSurv = clamp(walkScalar, 0.08f, 0.96f);
                        if (rand01(rng) > pSurv) break;
                        walkScalar /= pSurv;
                    }
                }

                // Clean exit fallback if ultra-high-albedo channel reaches 64 steps without exiting
                if (!exited) {
                    SssBoundaryHit projHit = traceSssBoundary(walkPos, walkDir, 1e4f, hit.objId);
                    if (projHit.valid) {
                        exitHit = projHit;
                        walkScalar *= albC;
                        exited = true;
                    }
                }

                if (!exited) break;
                float3 chMask = (ch == 0u) ? float3(1, 0, 0) : ((ch == 1u) ? float3(0, 1, 0) : float3(0, 0, 1));
                throughput *= chMask * (walkScalar / max(pCh, 1e-4f));

                // Direct NEE + SkyDome at SSS exit point
                float3 exitDirect = evalSssExitDirect(exitHit.pos, exitHit.outGeomN, exitHit.outShadN, hit.objId, inVolMesh, volMeshMatId, rng);
                float3 exitContrib = throughput * exitDirect;
                if (bounce > 0u && effClamp > 0.0f) {
                    float pk = max(exitContrib.r, max(exitContrib.g, exitContrib.b));
                    if (pk > effClamp) exitContrib *= effClamp / pk;
                }
                if (bounce > 0u && pathIsPrimarySpec) radSpec += exitContrib;
                else radDiff += exitContrib;

                // Continue 1 indirect diffuse bounce out of the SSS exit surface (illuminates bottom from table!)
                if (diffDepth >= gMaxDiffDepth) break;
                diffDepth++;
                if (bounce == 0u) pathIsPrimarySpec = false;
                float3 outDir = sampleCosineHemisphere(exitHit.outShadN, rand2(rng));
                prevBsdfPdf = max(dot(exitHit.outShadN, outDir), 1e-5f) * INV_PI;
                prevSampledSpec = false;
                rayOrig = exitHit.pos + exitHit.outGeomN * 2e-3f;
                rayDir = outDir;
                continue;
            }

            if (lobeType == 2u) {
                // --- Dielectric Transmission / Refraction Entry (Honey / Jade / Glass) ---
                if (transDepth >= gMaxTransDepth) break;
                transDepth++;
                if (bounce == 0u) {
                    pathIsPrimarySpec = (em.transAlpha < 0.04f);
                    // Only pass DLSS-RR guides through deterministically when Fresnel == 0 (air-to-air IOR=1.0 without thin-film)
                    // so curved reflective glass/bubbles never get 80/20 salt-and-pepper normal maps!
                    if (em.specIOR <= 1.001f && em.thinFilmThickness <= 1e-3f && em.transmission > 0.35f) {
                        passGuideThrough = true;
                    }
                }
                throughput *= bsdfWeight;
                prevBsdfPdf = -1.0f;
                prevSampledSpec = (em.transAlpha < 0.04f);
                rayOrig = hit.pos - hit.geomN * 2e-3f;
                rayDir = nextDir;
                if (!em.thinWalled && (sampledIor > 1.001f || em.transDepth > 1e-5f)) {
                    inMedium = true;
                    medIor = sampledIor;
                    medDepth = em.transDepth;
                    if (medDepth > 1e-5f) {
                        medSigmaA = -log(max(em.transColor, float3(1e-4f, 1e-4f, 1e-4f))) / medDepth;
                        medSigmaS = em.transScatter / medDepth;
                        medAniso = em.transScatterAniso;
                    } else {
                        medSigmaA = float3(0, 0, 0);
                        medSigmaS = float3(0, 0, 0);
                        medAniso = 0.0f;
                    }
                }
                continue;
            }

            pureTransPath = false;
            bool sampledSpec = (lobeType == 1u);
            if (sampledSpec) {
                if (specDepth >= gMaxSpecDepth) break;
                specDepth++;
            } else {
                if (diffDepth >= gMaxDiffDepth) break;
                diffDepth++;
            }

            if (bounce == 0u) {
                pathIsPrimarySpec = sampledSpec;
            }

            throughput *= bsdfWeight;
            prevBsdfPdf = bsdfPdf;
            prevSampledSpec = sampledSpec;
            prevObjId = hit.objId;
            prevN = N;

            // Russian Roulette after bounce 1
            if (bounce >= 1u) {
                float pSurvive = clamp(max(throughput.r, max(throughput.g, throughput.b)), 0.05f, 0.95f);
                if (rand01(rng) > pSurvive) break;
                throughput /= pSurvive;
            }

            rayOrig = hit.pos + hit.geomN * 2e-3f;
            rayDir = nextDir;
        }

        // Composite any semi-transparent front-to-back toon layers (clouds/glass/flames/decals)
        // that passed through to a PBR surface or background sky!
        if (toonTransRemain < 0.999f) {
            radDiff = toonColorAccum + toonTransRemain * radDiff;
            radSpec = toonTransRemain * radSpec;
            float outA = saturate((1.0f - toonTransRemain) + toonTransRemain * sampleAlpha);
            sampleAlpha = outA;
            hitAlpha = max(hitAlpha, outA);
            if (s == 0u && !hasToonDepth && outA > 0.01f) {
                firstAlbedo = max(radDiff, float3(0.05f, 0.05f, 0.05f));
                firstRoughness = 1.0f;
                firstRrDiffAlbedo = saturate(radDiff);
            }
        }

        // Guard against NaN/Inf and extreme single-ray fireflies
        if (any(isnan(radDiff)) || any(isinf(radDiff))) radDiff = float3(0, 0, 0);
        if (any(isnan(radSpec)) || any(isinf(radSpec))) radSpec = float3(0, 0, 0);
        float dPeak = max(radDiff.r, max(radDiff.g, radDiff.b));
        if (dPeak > 25.0f) radDiff *= (25.0f / dPeak);
        float maxSpecPeak = (primaryRough < 0.04f) ? 50.0f : 12.0f;
        float sPeak = max(radSpec.r, max(radSpec.g, radSpec.b));
        if (sPeak > maxSpecPeak) radSpec *= (maxSpecPeak / sPeak);
        sumDiff += max(radDiff, float3(0, 0, 0));
        sumSpec += max(radSpec, float3(0, 0, 0));
        sumAlpha += sampleAlpha;
        if (gVolFogMode != 0u || ((gSceneFlags & 8u) != 0u)) {
            sumVolFog += sampleDidVolFog ? sampleVolFog : float4(0.0f, 0.0f, 0.0f, 1.0f);
        }
        if (dofActive) {
            sumAlbedo += sampleAlbedo;
            sumNormal += sampleNormal;
        }
        // Deterministic noise-free aiToon pixel: skip redundant samples s=1..spp-1
        // (unless stochastic area/disk/mesh lights illuminated the toon surface)!
        if (s == 0u && spp > 1u && sampleWasPureToon && !toonUsedStochasticLight && !dofActive && !sampleDidVolFog) {
            sumDiff *= float(spp);
            sumSpec *= float(spp);
            sumAlpha *= float(spp);
            break;
        }
    }

    float3 batchDiff = sumDiff / float(spp);
    float3 batchSpec = sumSpec / float(spp);
    float batchAlpha = dofActive ? (sumAlpha / float(spp)) : hitAlpha;

    const bool writeVolFog = (gVolFogMode != 0u) || ((gSceneFlags & 8u) != 0u);
    if (gSampleIndex == 0u) {
        gAccumColor[tid.xy] = float4(batchDiff, batchAlpha);
        gAccumSpec[tid.xy] = float4(batchSpec, batchAlpha);
        gAlbedoOut[tid.xy] = float4(dofActive ? (sumAlbedo / float(spp)) : firstAlbedo, firstRoughness);
        gNormalDepthOut[tid.xy] = float4(dofActive ? (sumNormal / float(spp)) : firstNormal, firstLinDepth);
        gNdcDepthOut[tid.xy] = firstNdcDepth;
        gCompDepthOut[tid.xy] = firstCompDepth;
        gMotionVecOut[tid.xy] = firstMotionVec;
        gRrDiffAlbedoOut[tid.xy] = float4(firstRrDiffAlbedo, 1.0f);
        gRrSpecAlbedoOut[tid.xy] = float4(firstRrSpecAlbedo, 1.0f);
        gRrNormRoughOut[tid.xy] = float4(firstNormal, firstRoughness);
        gRrSpecHitDistOut[tid.xy] = firstSpecHitDist;
        if (writeVolFog) {
            gAccumVolFog[tid.xy] = sumVolFog / float(spp);
        }
    } else {
        float4 prevD = gAccumColor[tid.xy];
        float4 prevS = gAccumSpec[tid.xy];
        float totalS = float(gSampleIndex + spp);
        float wNew = float(spp) / totalS;
        float outAlpha = dofActive ? lerp(prevD.a, batchAlpha, wNew) : max(prevD.a, hitAlpha);
        gAccumColor[tid.xy] = float4(lerp(prevD.rgb, batchDiff, wNew), outAlpha);
        gAccumSpec[tid.xy] = float4(lerp(prevS.rgb, batchSpec, wNew), outAlpha);
        if (dofActive) {
            float4 prevAlb = gAlbedoOut[tid.xy];
            float4 prevND = gNormalDepthOut[tid.xy];
            gAlbedoOut[tid.xy] = float4(lerp(prevAlb.rgb, sumAlbedo / float(spp), wNew), prevAlb.a);
            gNormalDepthOut[tid.xy] = float4(lerp(prevND.xyz, sumNormal / float(spp), wNew), prevND.w);
        }
        gMotionVecOut[tid.xy] = float2(0.0f, 0.0f);
        if (writeVolFog) {
            float4 prevV = gAccumVolFog[tid.xy];
            float4 batchV = sumVolFog / float(spp);
            gAccumVolFog[tid.xy] = lerp(prevV, batchV, wNew);
        }
    }
}
