// ReaPencil Dedicated DX12 General Arnold OSL VM Compute Shader (rtx_osl_eval.hlsl)
// High-throughput SRAM-backed OSL VM:
//   - [numthreads(8, 4, 1)] (1 warp = 32 lanes) with bank-conflict-free SOA groupshared register file
//     gsRegs[72][32] (ZERO GDDR6X local-memory spill!)
//   - Direct L1-cached gOslParams reads + flat register-only probe/bus override table (no stageParams[64]!)
//   - [branch] switch (op) jump table with lazy operand reads
//   - Exact signed int16x2 SNORM unpackOctNormal matching rtx_pathtracer.hlsl
//   - Built-in Arnold aiAmbientOcclusion (hemisphere + directional custom normal) & aiCurvature probes
//   - Silhouette-safe 2x2 pixel-quad ray differentials + 6 OSL coordinate spaces (display-scaled raster)

static const float PI = 3.14159265359f;
static const float TWO_PI = 6.28318530718f;
#ifndef MAX_SRAM_REGS_VAL
#define MAX_SRAM_REGS_VAL 72u
#endif
static const uint MAX_SRAM_REGS = MAX_SRAM_REGS_VAL;

struct RtxVertex {
    float3 pos;
    uint octNormal;
    float2 uv;
    uint uv1Half2;
};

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
    uint flags;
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
    uint sssType;
    int coatTexIdx;
    uint projLayerStart;
    uint projLayerCount;
    int transProjLayer;
    float thinFilmThickness;
    float thinFilmIOR;
    float transDispersion;
    float pad2;
    int oslBindingIdx;
};

struct RtxOslInstr {
    uint opDst;
    uint a;
    uint b;
    uint c;
};

struct RtxOslProbe {
    uint type;             // 0=AO, 1=Curvature
    uint flags;            // AO: bit0=customNormal, bit1=invertN, bit2=selfOnly | Curv: bits0..1=output(0=convex,1=concave,2=both), bit2=selfOnly
    uint samples;
    uint targetParamSlot;
    float4 param0;         // AO: (near, far, spread, falloff) | Curv: (radius, spread, threshold, bias)
    float4 param1;         // AO: (customNormal.xyz, 0) | Curv: (multiply, 0, 0, 0)
    float4 colorWhite;
    float4 colorBlack;
};

struct RtxOslStage {
    uint instrStart;
    uint instrCount;
    uint constStart;
    uint paramStart;
    uint probeStart;
    uint probeCount;
    uint mode;             // 0=channelDriver, 1=mixEmissiveOverlay, 2=mixLitOverlay
    uint flags;            // bit0=normalIsWorldSpace, bit1=mixUsesLum, bits8..15=numRegs
    uint outRegs0;         // byte0=baseColor, byte1=normal, byte2=rough, byte3=metal (255=unused)
    uint outRegs1;         // byte0=emitOrMix, byte1=busOut0, byte2=busOut1, byte3=busOut0Slot
    uint busInPacked0;     // low16: srcBus|(dstParam<<8), high16: srcBus|(dstParam<<8) (0xFFFF=unused)
    uint busInPacked1;     // low16: srcBus|(dstParam<<8), high16: srcBus|(dstParam<<8) (0xFFFF=unused)
    float4 overlayColor;   // (r, g, b, weight)
    float4 overlayPbr;     // (roughness, metalness, specWeight, baseWeight)
};

struct RtxOslBinding {
    uint stageStart;
    uint stageCount;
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
    uint gVolFogMode;
    float gVolFogDensity;
    float gVolFogAniso;
    float gVolFogAtten;
    float3 gVolFogColor;
    float gVolFogMaxDist;
    float3 gVolFogAttenColor;
    float gVolFogHeight;
    float3 gVolFogGroundPt;
    float gVolFogAffectCam;
    float3 gVolFogGroundN;
    uint gVolFogSamples;
    float gSkyVolumeScale;
    uint gLightLinkObjCount;
    uint gLightBlockerCount;
    uint gSceneFlags;
    float3 gCamRight;
    float gDofApertureRadius;
    float3 gCamUp;
    float gDofFocusDist;
    float3 gCamFwd;
    uint gDofBlades;
    float gDofRotationRad;
    float gDofCurvature;
    float gDofAspectRatio;
    float gCamNear;
    uint gToonLightCount;
    uint gToonEnergyConserving;
    float gToonShadowDensity;
    uint gToonCastShadows;
    float4 gToonLightDirFlags[4];
    float4 gToonLightColorLum[4];
    uint gTemporalSeed;
    uint gDynVertStart;
    uint gOverlayVertStart;
    uint gPrevInstCount;
    float4 gRevDepthViewCol2;
    float4 gRevDepthProjCoeffs;
    uint gHasRevDepthCoeffs;
    float3 gCamRayOrigin;
    uint gDispWidth;
    uint gDispHeight;
};

// Shared scene SRVs (t0..t8)
RaytracingAccelerationStructure gScene : register(t0);
StructuredBuffer<RtxVertex> gVertices : register(t1);
StructuredBuffer<uint> gIndices : register(t2);
StructuredBuffer<uint> gTriMatIds : register(t3);
StructuredBuffer<RtxMaterial> gMaterials : register(t4);
StructuredBuffer<uint> gInstanceFirstTri : register(t8);

struct RtxMat3x4 {
    float4 r0;
    float4 r1;
    float4 r2;
};

// OSL VM buffers (t9..t16)
StructuredBuffer<RtxOslInstr> gOslInstrs : register(t9);
StructuredBuffer<float4> gOslConsts : register(t10);
StructuredBuffer<float4> gOslParams : register(t11);
StructuredBuffer<RtxOslProbe> gOslProbes : register(t12);
StructuredBuffer<RtxOslStage> gOslStages : register(t13);
StructuredBuffer<RtxOslBinding> gOslBindings : register(t14);
StructuredBuffer<RtxMat3x4> gObjInvWorld : register(t15);
StructuredBuffer<RtxMat3x4> gObjToWorld : register(t16);

// Bindless textures (space1)
Texture2D<float4> gTextures[] : register(t0, space1);
SamplerState gLinearWrap : register(s0);

// Output G-buffers (u0..u2)
RWTexture2D<float4> gOslOutBaseLit : register(u0);
RWTexture2D<float4> gOslOutNormRough : register(u1);
RWTexture2D<float4> gOslOutEmitMetal : register(u2);

// On-chip 1-warp (8x4 = 32 lanes) shared memory:
//   - 2 KB pixel-quad buffers for silhouette-safe screen-space differentials
//   - 27.6 KB SOA bank-conflict-free VM register file gsRegs[reg][lane] (total 29.7 KB < 32 KB limit!)
groupshared float4 gsPosDepth[32];
groupshared float4 gsNormValid[32];
groupshared float4 gsGeomUv[32];
groupshared float4 gsViewDir[32];
groupshared float3 gsRegs[MAX_SRAM_REGS][32];

// Exact signed int16x2 SNORM octahedral normal unpack (matches rtx_pathtracer.hlsl!)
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

void buildOrthonormalBasis(float3 N, out float3 T, out float3 B) {
    float3 up = (abs(N.y) < 0.999f) ? float3(0.0f, 1.0f, 0.0f) : float3(1.0f, 0.0f, 0.0f);
    T = normalize(cross(up, N));
    B = cross(N, T);
}

// --- OSL Procedural Noise (CellNoise, Perlin / UPerlin, Hash) ---
uint oslHashInt3(int3 p) {
    uint h = (uint)p.x * 1619u + (uint)p.y * 31337u + (uint)p.z * 6971u + 1013904223u;
    h = (h ^ (h >> 13u)) * 1274126177u;
    return h ^ (h >> 16u);
}

float oslHashFloat3(int3 p) {
    return (float)(oslHashInt3(p) & 0x00FFFFFFu) * (1.0f / 16777216.0f);
}

float3 oslCellNoise3(float3 p, bool isCol) {
    int3 ip = (int3)floor(p);
    float r = oslHashFloat3(ip);
    if (!isCol) return float3(r, r, r);
    float g = oslHashFloat3(ip + int3(17, 31, 53));
    float b = oslHashFloat3(ip + int3(67, 89, 113));
    return float3(r, g, b);
}

float oslPerlinGrad(int3 g, float3 d) {
    uint h = oslHashInt3(g) & 15u;
    float u = (h < 8u) ? d.x : d.y;
    float v = (h < 4u) ? d.y : ((h == 12u || h == 14u) ? d.x : d.z);
    return (((h & 1u) == 0u) ? u : -u) + (((h & 2u) == 0u) ? v : -v);
}

float oslPerlin2(float2 p) {
    int2 ip = (int2)floor(p);
    float2 f = p - (float2)ip;
    float2 u = f * f * f * (f * (f * 6.0f - 15.0f) + 10.0f);
    float c00 = oslPerlinGrad(int3(ip.x,     ip.y,     0), float3(f.x,        f.y,        0.0f));
    float c10 = oslPerlinGrad(int3(ip.x + 1, ip.y,     0), float3(f.x - 1.0f, f.y,        0.0f));
    float c01 = oslPerlinGrad(int3(ip.x,     ip.y + 1, 0), float3(f.x,        f.y - 1.0f, 0.0f));
    float c11 = oslPerlinGrad(int3(ip.x + 1, ip.y + 1, 0), float3(f.x - 1.0f, f.y - 1.0f, 0.0f));
    return lerp(lerp(c00, c10, u.x), lerp(c01, c11, u.x), u.y);
}

float oslPerlin3(float3 p) {
    int3 ip = (int3)floor(p);
    float3 f = p - (float3)ip;
    float3 u = f * f * f * (f * (f * 6.0f - 15.0f) + 10.0f);
    float c000 = oslPerlinGrad(ip + int3(0, 0, 0), f - float3(0, 0, 0));
    float c100 = oslPerlinGrad(ip + int3(1, 0, 0), f - float3(1, 0, 0));
    float c010 = oslPerlinGrad(ip + int3(0, 1, 0), f - float3(0, 1, 0));
    float c110 = oslPerlinGrad(ip + int3(1, 1, 0), f - float3(1, 1, 0));
    float c001 = oslPerlinGrad(ip + int3(0, 0, 1), f - float3(0, 0, 1));
    float c101 = oslPerlinGrad(ip + int3(1, 0, 1), f - float3(1, 0, 1));
    float c011 = oslPerlinGrad(ip + int3(0, 1, 1), f - float3(0, 1, 1));
    float c111 = oslPerlinGrad(ip + int3(1, 1, 1), f - float3(1, 1, 1));
    float x00 = lerp(c000, c100, u.x);
    float x10 = lerp(c010, c110, u.x);
    float x01 = lerp(c001, c101, u.x);
    float x11 = lerp(c011, c111, u.x);
    return lerp(lerp(x00, x10, u.y), lerp(x01, x11, u.y), u.z);
}

float3 oslNoiseEval(float3 p, uint dim, uint kind, bool isCol) {
    if (kind == 2u || kind == 5u) {
        return oslCellNoise3(p, isCol);
    }
    bool unsignedKind = (kind == 1u || kind == 4u);
    // Fast 2D Perlin path (4 corners instead of 8 -> 2x faster for 2D OSL noise calls!)
    float v0 = (dim <= 2u) ? oslPerlin2(p.xy) : oslPerlin3(p);
    if (unsignedKind) v0 = 0.5f + 0.5f * v0;
    if (!isCol) return float3(v0, v0, v0);
    float v1 = (dim <= 2u) ? oslPerlin2(p.xy + float2(31.7f, 17.3f)) : oslPerlin3(p + float3(31.7f, 17.3f, 11.1f));
    float v2 = (dim <= 2u) ? oslPerlin2(p.xy + float2(63.1f, 47.9f)) : oslPerlin3(p + float3(63.1f, 47.9f, 29.3f));
    if (unsignedKind) {
        v1 = 0.5f + 0.5f * v1;
        v2 = 0.5f + 0.5f * v2;
    }
    return float3(v0, v1, v2);
}

// --- Coordinate Space Transforms (0=world/common, 1=object, 2=camera, 3=screen, 4=NDC, 5=raster) ---
float3 mulPoint3x4(float3x4 m, float3 p) {
    return mul(m, float4(p, 1.0f));
}
float3 mulVec3x4(float3x4 m, float3 v) {
    return mul((float3x3)m, v);
}
float3 mulNormal3x4(float3x4 invM, float3 n) {
    return mul(n, (float3x3)invM);
}

float3 spaceToWorldP(float3 p, uint sp, float3x4 o2w) {
    if (sp == 0u) return p;
    if (sp == 1u) return mulPoint3x4(o2w, p);
    if (sp == 2u) return gCamPos + gCamRight * p.x + gCamUp * p.y - gCamFwd * p.z;
    return p;
}
float3 worldToSpaceP(float3 p, uint sp, float3x4 w2o) {
    if (sp == 0u) return p;
    if (sp == 1u) return mulPoint3x4(w2o, p);
    if (sp == 2u) {
        float3 d = p - gCamPos;
        return float3(dot(d, gCamRight), dot(d, gCamUp), -dot(d, gCamFwd));
    }
    float4 clipP = mul(gViewProj, float4(p, 1.0f));
    float invW = 1.0f / max(abs(clipP.w), 1e-6f);
    float3 sc = float3(clipP.x * invW, clipP.y * invW, clipP.z * invW);
    if (sp == 3u) return sc;
    float2 ndc01 = float2(sc.x * 0.5f + 0.5f, 0.5f - sc.y * 0.5f);
    if (sp == 4u) return float3(ndc01, sc.z);
    float rW = (gDispWidth > 0u) ? (float)gDispWidth : (float)gWidth;
    float rH = (gDispHeight > 0u) ? (float)gDispHeight : (float)gHeight;
    return float3(ndc01.x * rW, ndc01.y * rH, sc.z);
}
float3 spaceToWorldV(float3 v, uint sp, float3x4 o2w) {
    if (sp == 0u) return v;
    if (sp == 1u) return mulVec3x4(o2w, v);
    if (sp == 2u) return gCamRight * v.x + gCamUp * v.y - gCamFwd * v.z;
    return v;
}
float3 worldToSpaceV(float3 v, uint sp, float3x4 w2o, float3 refWorldP) {
    if (sp == 0u) return v;
    if (sp == 1u) return mulVec3x4(w2o, v);
    if (sp == 2u) return float3(dot(v, gCamRight), dot(v, gCamUp), -dot(v, gCamFwd));
    float3 p0 = worldToSpaceP(refWorldP, sp, w2o);
    float3 p1 = worldToSpaceP(refWorldP + v, sp, w2o);
    return p1 - p0;
}
float3 transformSpaceN(float3 n, uint fromSp, uint toSp, float3x4 o2w, float3x4 w2o) {
    if (fromSp == toSp) return n;
    float3 wn = n;
    if (fromSp == 1u) wn = mulNormal3x4(w2o, n);
    else if (fromSp == 2u) wn = gCamRight * n.x + gCamUp * n.y - gCamFwd * n.z;
    if (toSp == 0u) return wn;
    if (toSp == 1u) return mulNormal3x4(o2w, wn);
    if (toSp == 2u) return float3(dot(wn, gCamRight), dot(wn, gCamUp), -dot(wn, gCamFwd));
    return wn;
}

// --- Built-in Arnold GPU Probe Evaluators (aiAmbientOcclusion & aiCurvature) ---
float3 evalArnoldAOProbe(RtxOslProbe pr, float3 pos, float3 shadN, float3 geomN, uint selfObjId, float hitT, bool fastMode, inout uint rng) {
    bool useCustomN = ((pr.flags & 1u) != 0u);
    bool invN = ((pr.flags & 2u) != 0u);
    bool selfOnly = ((pr.flags & 4u) != 0u);
    float3 axis = useCustomN ? normalize(pr.param1.xyz) : (invN ? -shadN : shadN);
    float3 gBiasN = (dot(geomN, axis) >= 0.0f) ? geomN : -geomN;
    float nearClip = max(pr.param0.x, 1e-4f);
    float farClip = max(pr.param0.y, nearClip + 1e-3f);
    float spread = saturate(pr.param0.z);
    float falloff = max(pr.param0.w, 0.0f);
    uint nSamp = fastMode ? 1u : clamp(pr.samples, 1u, 4u);

    float3 T, B;
    buildOrthonormalBasis(axis, T, B);
    float maxCos = cos(spread * (PI * 0.5f));
    float3 orig = pos + gBiasN * max(1.5e-3f, hitT * 1.2e-4f);

    float occSum = 0.0f;
    [loop]
    for (uint s = 0u; s < nSamp; ++s) {
        float3 dir;
        if (spread <= 1e-4f) {
            dir = axis;
        } else {
            float2 xi = rand2(rng);
            float cosTheta = lerp(1.0f, maxCos, xi.x);
            float sinTheta = sqrt(max(1.0f - cosTheta * cosTheta, 0.0f));
            float phi = TWO_PI * xi.y;
            dir = normalize(T * (cos(phi) * sinTheta) + B * (sin(phi) * sinTheta) + axis * cosTheta);
        }
        RayDesc ray;
        ray.Origin = orig;
        ray.Direction = dir;
        ray.TMin = nearClip;
        ray.TMax = farClip;
        RayQuery<RAY_FLAG_FORCE_OPAQUE | RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> q;
        q.TraceRayInline(gScene, RAY_FLAG_FORCE_OPAQUE, 0x02u, ray);
        q.Proceed();
        if (q.CommittedStatus() == COMMITTED_TRIANGLE_HIT) {
            bool countHit = true;
            if (selfOnly && selfObjId != 0u) {
                uint triIdx = gInstanceFirstTri[q.CommittedInstanceID()] + q.CommittedPrimitiveIndex();
                uint hitObj = gTriMatIds[triIdx] >> 16u;
                countHit = (hitObj == selfObjId);
            }
            if (countHit) {
                float tHit = q.CommittedRayT();
                float atten = (falloff > 1e-5f) ? exp(-falloff * tHit) : 1.0f;
                occSum += atten;
            }
        }
    }
    float avgOcc = occSum / (float)nSamp;
    return lerp(pr.colorWhite.rgb, pr.colorBlack.rgb, saturate(avgOcc));
}

float3 evalArnoldCurvatureProbe(RtxOslProbe pr, float3 pos, float3 shadN, float3 geomN, uint selfObjId, float hitT, bool fastMode, inout uint rng) {
    uint outMode = pr.flags & 3u; // 0=convex, 1=concave, 2=both
    float radius = max(pr.param0.x, 1e-3f);
    float threshold = pr.param0.z;
    float bias = clamp(pr.param0.w, 0.001f, 0.999f);
    float mult = pr.param1.x;
    uint nSamp = fastMode ? 1u : clamp(pr.samples, 1u, 3u);

    float3 T, B;
    buildOrthonormalBasis(shadN, T, B);
    float rot = TWO_PI * rand01(rng);
    float curvSum = 0.0f;
    float validCount = 0.0f;

    [loop]
    for (uint s = 0u; s < nSamp; ++s) {
        float ang = rot + ((float)s + rand01(rng)) * (TWO_PI / (float)nSamp);
        float rOff = radius * sqrt(0.35f + 0.65f * rand01(rng));
        float3 tanDir = T * cos(ang) + B * sin(ang);
        float3 pStart = pos + tanDir * rOff + shadN * (radius * 0.75f);
        RayDesc ray;
        ray.Origin = pStart;
        ray.Direction = -shadN;
        ray.TMin = 1e-4f;
        ray.TMax = radius * 1.55f;
        RayQuery<RAY_FLAG_FORCE_OPAQUE | RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> q;
        q.TraceRayInline(gScene, RAY_FLAG_FORCE_OPAQUE, 0x01u, ray);
        q.Proceed();
        if (q.CommittedStatus() == COMMITTED_TRIANGLE_HIT) {
            float3 hitP = pStart - shadN * q.CommittedRayT();
            float dh = dot(hitP - pos, shadN) / radius;
            float val = 0.0f;
            if (outMode == 0u) val = max(-dh, 0.0f);
            else if (outMode == 1u) val = max(dh, 0.0f);
            else val = abs(dh);
            curvSum += val;
            validCount += 1.0f;
        } else if (outMode == 0u || outMode == 2u) {
            curvSum += 0.65f;
            validCount += 1.0f;
        }
    }
    float c = (validCount > 0.0f) ? (curvSum / validCount) : 0.0f;
    c = max(c - threshold, 0.0f) * mult;
    if (abs(bias - 0.5f) > 1e-3f) {
        float p = log(bias) / log(0.5f);
        c = pow(saturate(c), p);
    }
    c = saturate(c);
    return float3(c, c, c);
}

// --- Flat Register-Only Parameter Override Table (ZERO local memory spill!) ---
struct OslParamOverrides {
    uint count;
    uint s0, s1, s2, s3, s4, s5, s6, s7;
    float3 v0, v1, v2, v3, v4, v5, v6, v7;
};

void addParamOverride(inout OslParamOverrides ov, uint slot, float3 val) {
    uint idx = ov.count;
    if (idx == 0u)      { ov.s0 = slot; ov.v0 = val; ov.count = 1u; }
    else if (idx == 1u) { ov.s1 = slot; ov.v1 = val; ov.count = 2u; }
    else if (idx == 2u) { ov.s2 = slot; ov.v2 = val; ov.count = 3u; }
    else if (idx == 3u) { ov.s3 = slot; ov.v3 = val; ov.count = 4u; }
    else if (idx == 4u) { ov.s4 = slot; ov.v4 = val; ov.count = 5u; }
    else if (idx == 5u) { ov.s5 = slot; ov.v5 = val; ov.count = 6u; }
    else if (idx == 6u) { ov.s6 = slot; ov.v6 = val; ov.count = 7u; }
    else if (idx == 7u) { ov.s7 = slot; ov.v7 = val; ov.count = 8u; }
}

float3 readOslParam(uint slot, uint paramStart, OslParamOverrides ov) {
    if (ov.count > 0u) {
        if (slot == ov.s0) return ov.v0;
        if (ov.count > 1u && slot == ov.s1) return ov.v1;
        if (ov.count > 2u && slot == ov.s2) return ov.v2;
        if (ov.count > 3u && slot == ov.s3) return ov.v3;
        if (ov.count > 4u && slot == ov.s4) return ov.v4;
        if (ov.count > 5u && slot == ov.s5) return ov.v5;
        if (ov.count > 6u && slot == ov.s6) return ov.v6;
        if (ov.count > 7u && slot == ov.s7) return ov.v7;
    }
    return gOslParams[paramStart + slot].xyz;
}

// --- General GPU OSL VM Execution Engine (SRAM-backed!) ---
struct OslExecCtx {
    float3 P;
    float3 N;
    float3 Ng;
    float3 I;
    float2 uv;
    float3 dPdx;
    float3 dPdy;
    float3 dNdx;
    float3 dNdy;
    float2 dUVdx;
    float2 dUVdy;
    float3 dNgdx;
    float3 dNgdy;
    float3 dIdx;
    float3 dIdy;
    float3x4 o2w;
    float3x4 w2o;
};

float3 readOslOp(uint idx, uint lane, uint paramStart, uint constStart, OslParamOverrides ov, OslExecCtx ctx) {
    if (idx < 96u) {
        return (idx < MAX_SRAM_REGS) ? gsRegs[idx][lane] : float3(0.0f, 0.0f, 0.0f);
    }
    if (idx < 192u) {
        return readOslParam(idx - 96u, paramStart, ov);
    }
    if (idx < 256u) {
        switch (idx - 192u) {
            case 0u:  return ctx.P;
            case 1u:  return ctx.N;
            case 2u:  return ctx.Ng;
            case 3u:  return ctx.I;
            case 4u:  return ctx.uv.xxx;
            case 5u:  return ctx.uv.yyy;
            case 6u:  return ctx.dPdx;
            case 7u:  return ctx.dPdy;
            case 8u:  return ctx.dNdx;
            case 9u:  return ctx.dNdy;
            case 10u: return ctx.dUVdx.xxx;
            case 11u: return ctx.dUVdy.xxx;
            case 12u: return ctx.dUVdx.yyy;
            case 13u: return ctx.dUVdy.yyy;
            case 14u: return ctx.dNgdx;
            case 15u: return ctx.dNgdy;
            case 16u: return ctx.dIdx;
            case 17u: return ctx.dIdy;
            default:  return float3(0.0f, 0.0f, 0.0f);
        }
    }
    return gOslConsts[constStart + (idx - 256u)].xyz;
}

void runOslVmProgramSram(
    RtxOslStage stg,
    uint lane,
    OslExecCtx ctx,
    OslParamOverrides ov
) {
    uint numRegs = (stg.flags >> 8u) & 0xFFu;
    uint clearCount = (numRegs > 0u) ? min(numRegs, MAX_SRAM_REGS) : MAX_SRAM_REGS;
    [loop]
    for (uint r = 0u; r < clearCount; ++r) {
        gsRegs[r][lane] = float3(0.0f, 0.0f, 0.0f);
    }

    uint pc = 0u;
    const uint nIns = stg.instrCount;
    const uint maxSteps = 8192u;

    [loop]
    for (uint vmStep = 0u; vmStep < maxSteps && pc < nIns; ++vmStep) {
        RtxOslInstr ins = gOslInstrs[stg.instrStart + pc];
        uint op  = ins.opDst & 0xFFu;
        uint dst = (ins.opDst >> 8u) & 0xFFu;
        uint sub = (ins.opDst >> 16u) & 0xFFu;
        pc++;

        if (op == 54u) break; // OP_RET
        if (op == 52u) { pc = ins.a; continue; } // OP_JMP
        if (op == 53u) { // OP_JZ
            float cond = readOslOp(ins.a, lane, stg.paramStart, stg.constStart, ov, ctx).x;
            if (abs(cond) < 0.5f) pc = ins.b;
            continue;
        }
        if (op == 0u || dst >= MAX_SRAM_REGS) continue;

        float3 va = readOslOp(ins.a, lane, stg.paramStart, stg.constStart, ov, ctx);
        float3 res = float3(0.0f, 0.0f, 0.0f);

        [branch]
        switch (op) {
            case 1u:  res = (sub == 1u) ? va.xxx : va; break; // OP_ASSIGN
            case 2u:  res = va + readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx); break;
            case 3u:  res = va - readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx); break;
            case 4u:  res = va * readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx); break;
            case 5u: {
                float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx);
                float3 safeB = float3(abs(vb.x) > 1e-12f ? vb.x : 1.0f, abs(vb.y) > 1e-12f ? vb.y : 1.0f, abs(vb.z) > 1e-12f ? vb.z : 1.0f);
                float3 maskB = float3(abs(vb.x) > 1e-12f ? 1.0f : 0.0f, abs(vb.y) > 1e-12f ? 1.0f : 0.0f, abs(vb.z) > 1e-12f ? 1.0f : 0.0f);
                res = (va / safeB) * maskB;
                break;
            }
            case 6u:  res = -va; break;
            case 7u: {
                float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx);
                float3 safeB = float3(abs(vb.x) > 1e-12f ? vb.x : 1.0f, abs(vb.y) > 1e-12f ? vb.y : 1.0f, abs(vb.z) > 1e-12f ? vb.z : 1.0f);
                res = (sub == 1u) ? fmod(va, safeB) : (va - safeB * floor(va / safeB));
                break;
            }
            case 8u: { // OP_COMPREF
                float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx);
                int ci = clamp((int)round(vb.x), 0, 2);
                float comp = (ci == 0) ? va.x : ((ci == 1) ? va.y : va.z);
                res = float3(comp, comp, comp);
                break;
            }
            case 9u: { // OP_COMPASSIGN
                float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx);
                int ci = clamp((int)round(vb.x), 0, 2);
                res = gsRegs[dst][lane];
                if (ci == 0) res.x = va.x;
                else if (ci == 1) res.y = va.x;
                else res.z = va.x;
                break;
            }
            case 10u: { // OP_MAKE_VEC3
                float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx);
                float3 vc = readOslOp(ins.c, lane, stg.paramStart, stg.constStart, ov, ctx);
                res = float3(va.x, vb.x, vc.x);
                break;
            }
            case 11u: res = abs(va); break;
            case 12u: res = floor(va); break;
            case 13u: res = ceil(va); break;
            case 14u: res = round(va); break;
            case 15u: res = trunc(va); break;
            case 16u: res = sqrt(max(va, 0.0f)); break;
            case 17u: {
                float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx);
                float3 pMask = float3((va.x != 0.0f || vb.x <= 0.0f) ? 1.0f : 0.0f,
                                      (va.y != 0.0f || vb.y <= 0.0f) ? 1.0f : 0.0f,
                                      (va.z != 0.0f || vb.z <= 0.0f) ? 1.0f : 0.0f);
                res = pow(max(abs(va), 1e-12f), vb) * pMask;
                break;
            }
            case 18u: res = exp(clamp(va, -80.0f, 80.0f)); break;
            case 19u: res = exp2(clamp(va, -80.0f, 80.0f)); break;
            case 20u: res = log(max(va, 1e-12f)); break;
            case 21u: res = log2(max(va, 1e-12f)); break;
            case 22u: res = sin(va); break;
            case 23u: res = cos(va); break;
            case 24u: res = tan(va); break;
            case 25u: res = asin(clamp(va, -1.0f, 1.0f)); break;
            case 26u: res = acos(clamp(va, -1.0f, 1.0f)); break;
            case 27u: res = atan(va); break;
            case 28u: res = atan2(va, readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx)); break;
            case 29u: res = sign(va); break;
            case 30u: res = min(va, readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx)); break;
            case 31u: res = max(va, readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx)); break;
            case 32u: {
                float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx);
                float3 vc = readOslOp(ins.c, lane, stg.paramStart, stg.constStart, ov, ctx);
                res = clamp(va, vb, vc);
                break;
            }
            case 33u: {
                float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx);
                float3 vc = readOslOp(ins.c, lane, stg.paramStart, stg.constStart, ov, ctx);
                res = lerp(va, vb, vc);
                break;
            }
            case 34u: res = step(va, readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx)); break;
            case 35u: {
                float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx);
                float3 vc = readOslOp(ins.c, lane, stg.paramStart, stg.constStart, ov, ctx);
                res = smoothstep(va, vb, vc);
                break;
            }
            case 36u: { float d = dot(va, readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx)); res = float3(d, d, d); break; }
            case 37u: res = cross(va, readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx)); break;
            case 38u: { float l = length(va); res = float3(l, l, l); break; }
            case 39u: { float l = distance(va, readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx)); res = float3(l, l, l); break; }
            case 40u: { float l = length(va); res = (l > 1e-12f) ? (va / l) : float3(0, 0, 0); break; }
            case 41u: { float lm = dot(va, float3(0.2126f, 0.7152f, 0.0722f)); res = float3(lm, lm, lm); break; }
            case 42u: { float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx); float f = ((sub == 1u) ? all(va == vb) : (va.x == vb.x)) ? 1.0f : 0.0f; res = float3(f, f, f); break; }
            case 43u: { float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx); float f = ((sub == 1u) ? any(va != vb) : (va.x != vb.x)) ? 1.0f : 0.0f; res = float3(f, f, f); break; }
            case 44u: { float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx); float f = (va.x < vb.x) ? 1.0f : 0.0f; res = float3(f, f, f); break; }
            case 45u: { float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx); float f = (va.x <= vb.x) ? 1.0f : 0.0f; res = float3(f, f, f); break; }
            case 46u: { float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx); float f = (va.x > vb.x) ? 1.0f : 0.0f; res = float3(f, f, f); break; }
            case 47u: { float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx); float f = (va.x >= vb.x) ? 1.0f : 0.0f; res = float3(f, f, f); break; }
            case 48u: { float f = (abs(va.x) < 0.5f) ? 1.0f : 0.0f; res = float3(f, f, f); break; }
            case 49u: { float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx); float f = (float)((int)va.x & (int)vb.x); res = float3(f, f, f); break; }
            case 50u: { float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx); float f = (float)((int)va.x | (int)vb.x); res = float3(f, f, f); break; }
            case 51u: { float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx); float f = (float)((int)va.x ^ (int)vb.x); res = float3(f, f, f); break; }
            case 55u: res = worldToSpaceP(spaceToWorldP(va, (sub >> 4u) & 15u, ctx.o2w), sub & 15u, ctx.w2o); break;
            case 56u: res = worldToSpaceV(spaceToWorldV(va, (sub >> 4u) & 15u, ctx.o2w), sub & 15u, ctx.w2o, ctx.P); break;
            case 57u: res = transformSpaceN(va, (sub >> 4u) & 15u, sub & 15u, ctx.o2w, ctx.w2o); break;
            case 58u: { // OP_CELLNOISE
                uint dim = sub & 3u;
                bool isCol = (((sub >> 2u) & 1u) != 0u);
                float3 coord = (dim == 1u) ? float3(va.x, 0.0f, 0.0f) : ((dim == 2u) ? float3(va.x, readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx).x, 0.0f) : va);
                res = oslCellNoise3(coord, isCol);
                break;
            }
            case 59u: { // OP_NOISE
                uint dim = sub & 3u;
                bool isCol = (((sub >> 2u) & 1u) != 0u);
                uint kind = (sub >> 3u) & 7u;
                float3 coord = (dim == 1u) ? float3(va.x, 0.0f, 0.0f) : ((dim == 2u) ? float3(va.x, readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx).x, 0.0f) : va);
                res = oslNoiseEval(coord, dim, kind, isCol);
                break;
            }
            case 60u: { // OP_TEXTURE (sub 0/1 = OSL 1-v, sub 2/3 = Maya direct v; odd = alpha)
                int texId = (int)round(va.x);
                if (texId >= 0) {
                    float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx);
                    float3 vc = readOslOp(ins.c, lane, stg.paramStart, stg.constStart, ov, ctx);
                    float vCoord = (sub >= 2u) ? vc.x : (1.0f - vc.x);
                    float4 s = gTextures[NonUniformResourceIndex(texId)].SampleLevel(gLinearWrap, float2(vb.x, vCoord), 0.0f);
                    res = ((sub & 1u) != 0u) ? s.aaa : s.rgb;
                }
                break;
            }
            case 61u: {
                float3 vb = readOslOp(ins.b, lane, stg.paramStart, stg.constStart, ov, ctx);
                res = sqrt(va * va + vb * vb);
                break;
            }
            case 62u: { // OP_EXT_MATH
                if (sub == 0u) res = sinh(clamp(va, -40.0f, 40.0f));
                else if (sub == 1u) res = cosh(clamp(va, -40.0f, 40.0f));
                else if (sub == 2u) res = tanh(va);
                else if (sub == 3u) res = sign(va) * pow(max(abs(va), 1e-12f), 1.0f / 3.0f);
                else if (sub == 4u) res = rsqrt(max(va, 1e-12f));
                break;
            }
            default: break;
        }
        gsRegs[dst][lane] = res;
    }
}

// --- Unified Probe Type 2: 2D Texture (`file` / `aiImage`) + optional `aiRange` remap/smoothstep ---
float3 evalTexture2DProbe(RtxOslProbe pr, float2 uv) {
    int texId = (int)pr.samples;
    if (texId < 0) return float3(1.0f, 1.0f, 1.0f);
    float2 st = uv;
    if ((pr.flags & 32u) != 0u) st = st.yx;
    if ((pr.flags & 64u) != 0u) st.x = 1.0f - st.x;
    if ((pr.flags & 128u) != 0u) st.y = 1.0f - st.y;
    float rot = pr.colorWhite.w;
    if (abs(rot) > 1e-5f) {
        float2 d = st - 0.5f;
        float cr = cos(rot), sr = sin(rot);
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
        if (sw == 1u) val = val.rrr;
        else if (sw == 2u) val = val.ggg;
        else if (sw == 3u) val = val.bbb;
        else if (sw == 4u) val = s.aaa;
    }
    if ((pr.flags & 4u) != 0u) {
        float inMin = pr.param1.x, inMax = pr.param1.y;
        float outMin = pr.param1.z, outMax = pr.param1.w;
        float3 t = ((pr.flags & 8u) != 0u)
            ? smoothstep(float3(inMin, inMin, inMin), float3(inMax, inMax, inMax), val)
            : saturate((val - inMin) / max(inMax - inMin, 1e-6f));
        float bias = pr.colorBlack.w;
        if (abs(bias - 0.5f) > 1e-4f) {
            float expV = log(clamp(bias, 0.001f, 0.999f)) / log(0.5f);
            t = pow(max(t, float3(1e-6f, 1e-6f, 1e-6f)), expV);
        }
        val = lerp(float3(outMin, outMin, outMin), float3(outMax, outMax, outMax), t);
    }
    return val;
}

// --- Unified Probe Type 3: Arnold `aiTriplanar` (3-axis world/object blend) ---
float3 evalTriplanarProbe(RtxOslProbe pr, float3 hitPos, float3 hitShadN, float3x4 hitW2O, float3x4 hitO2W) {
    int texId = (int)pr.samples;
    if (texId < 0) return float3(0.5f, 0.5f, 0.5f);
    uint cspace = pr.flags & 3u;
    float3 p = (cspace == 1u) ? mulPoint3x4(hitW2O, hitPos) : hitPos;
    float3 n = (cspace == 1u) ? normalize(mulNormal3x4(hitO2W, hitShadN)) : hitShadN;
    p = p * pr.param0.xyz + pr.param1.xyz;
    float3 an = abs(n);
    float maxN = max(an.x, max(an.y, an.z));
    float blend = max(pr.param0.w, 1e-4f);
    float3 w = max(an - (maxN - blend), float3(0.0f, 0.0f, 0.0f));
    w /= max(w.x + w.y + w.z, 1e-6f);
    float3 accum = float3(0.0f, 0.0f, 0.0f);
    bool useA = ((pr.flags & 8u) != 0u);
    if (w.x > 1e-4f) {
        float2 uvX = float2(p.z, p.y);
        float4 sx = gTextures[NonUniformResourceIndex(texId)].SampleLevel(gLinearWrap, uvX, 0.0f);
        accum += (useA ? sx.aaa : sx.rgb) * w.x;
    }
    if (w.y > 1e-4f) {
        float2 uvY = float2(p.x, p.z);
        float4 sy = gTextures[NonUniformResourceIndex(texId)].SampleLevel(gLinearWrap, uvY, 0.0f);
        accum += (useA ? sy.aaa : sy.rgb) * w.y;
    }
    if (w.z > 1e-4f) {
        float2 uvZ = float2(p.x, p.y);
        float4 sz = gTextures[NonUniformResourceIndex(texId)].SampleLevel(gLinearWrap, uvZ, 0.0f);
        accum += (useA ? sz.aaa : sz.rgb) * w.z;
    }
    return accum * pr.colorBlack.rgb;
}

// --- Register-local Opacity Cutout VM (safe inside divergent RayQuery non-opaque candidate loop!) ---
float3 readLocalOp(uint idx, float3 regs[24], uint paramStart, uint constStart, OslParamOverrides ov, OslExecCtx ctx) {
    if (idx < 96u) return (idx < 24u) ? regs[idx] : float3(0, 0, 0);
    if (idx < 192u) return readOslParam(idx - 96u, paramStart, ov);
    if (idx < 256u) {
        uint g = idx - 192u;
        if (g == 0u) return ctx.P;
        if (g == 1u) return ctx.N;
        if (g == 2u) return ctx.Ng;
        if (g == 3u) return ctx.I;
        if (g == 4u) return ctx.uv.xxx;
        if (g == 5u) return ctx.uv.yyy;
        return float3(0, 0, 0);
    }
    return gOslConsts[constStart + (idx - 256u)].xyz;
}

float evalOslOpacityStageLocal(RtxOslStage stg, OslExecCtx ctx) {
    OslParamOverrides ov;
    ov.count = 0u;
    ov.s0 = ov.s1 = ov.s2 = ov.s3 = ov.s4 = ov.s5 = ov.s6 = ov.s7 = 0xFFFFu;
    ov.v0 = ov.v1 = ov.v2 = ov.v3 = ov.v4 = ov.v5 = ov.v6 = ov.v7 = float3(0, 0, 0);
    uint nProbes = min(stg.probeCount, 6u);
    [loop]
    for (uint pri = 0u; pri < nProbes; ++pri) {
        RtxOslProbe pr = gOslProbes[stg.probeStart + pri];
        if (pr.targetParamSlot < 64u) {
            float3 pv = float3(1, 1, 1);
            if (pr.type == 2u) pv = evalTexture2DProbe(pr, ctx.uv);
            else if (pr.type == 3u) pv = evalTriplanarProbe(pr, ctx.P, ctx.N, ctx.w2o, ctx.o2w);
            addParamOverride(ov, pr.targetParamSlot, pv);
        }
    }
    float3 regs[24];
    [unroll] for (uint ri = 0u; ri < 24u; ++ri) regs[ri] = float3(0, 0, 0);
    uint pc = 0u;
    const uint nIns = min(stg.instrCount, 512u);
    [loop]
    for (uint vmStep = 0u; vmStep < 1024u && pc < nIns; ++vmStep) {
        RtxOslInstr ins = gOslInstrs[stg.instrStart + pc];
        uint op = ins.opDst & 0xFFu;
        uint dst = (ins.opDst >> 8u) & 0xFFu;
        uint sub = (ins.opDst >> 16u) & 0xFFu;
        pc++;
        if (op == 0u) continue;
        if (op == 54u) break;
        if (op == 52u) { pc = ins.a; continue; }
        float3 va = readLocalOp(ins.a, regs, stg.paramStart, stg.constStart, ov, ctx);
        if (op == 53u) { if (abs(va.x) < 0.5f) pc = ins.b; continue; }
        float3 res = float3(0, 0, 0);
        [branch]
        switch (op) {
            case 1u: res = (sub == 1u) ? va : va.xxx; break;
            case 2u: res = va + readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx); break;
            case 3u: res = va - readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx); break;
            case 4u: res = va * readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx); break;
            case 5u: { float3 vb = readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx); res = float3(abs(vb.x)>1e-12f?va.x/vb.x:0, abs(vb.y)>1e-12f?va.y/vb.y:0, abs(vb.z)>1e-12f?va.z/vb.z:0); break; }
            case 6u: res = -va; break;
            case 8u: { int ci = clamp((int)round(readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx).x), 0, 2); float cv = (ci==0)?va.x:((ci==1)?va.y:va.z); res = float3(cv,cv,cv); break; }
            case 10u: res = float3(va.x, readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx).x, readLocalOp(ins.c, regs, stg.paramStart, stg.constStart, ov, ctx).x); break;
            case 11u: res = abs(va); break;
            case 12u: res = floor(va); break;
            case 16u: res = sqrt(max(va, float3(0,0,0))); break;
            case 17u: res = pow(max(va, float3(1e-7f,1e-7f,1e-7f)), readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx)); break;
            case 30u: res = min(va, readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx)); break;
            case 31u: res = max(va, readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx)); break;
            case 32u: res = clamp(va, readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx), readLocalOp(ins.c, regs, stg.paramStart, stg.constStart, ov, ctx)); break;
            case 33u: res = lerp(va, readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx), readLocalOp(ins.c, regs, stg.paramStart, stg.constStart, ov, ctx)); break;
            case 34u: res = step(va, readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx)); break;
            case 35u: res = smoothstep(va, readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx), readLocalOp(ins.c, regs, stg.paramStart, stg.constStart, ov, ctx)); break;
            case 36u: { float d = dot(va, readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx)); res = float3(d,d,d); break; }
            case 38u: { float l = length(va); res = float3(l,l,l); break; }
            case 39u: { float l = length(va - readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx)); res = float3(l,l,l); break; }
            case 40u: { float l = length(va); res = (l > 1e-8f) ? (va / l) : float3(0,0,0); break; }
            case 41u: { float lm = dot(va, float3(0.2126f, 0.7152f, 0.0722f)); res = float3(lm,lm,lm); break; }
            case 42u: { float3 vb = readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx); float eq = (sub==1u)?((va.x==vb.x&&va.y==vb.y&&va.z==vb.z)?1:0):((va.x==vb.x)?1:0); res = float3(eq,eq,eq); break; }
            case 43u: { float3 vb = readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx); float ne = (sub==1u)?((va.x!=vb.x||va.y!=vb.y||va.z!=vb.z)?1:0):((va.x!=vb.x)?1:0); res = float3(ne,ne,ne); break; }
            case 44u: { float c = (va.x < readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx).x)?1:0; res = float3(c,c,c); break; }
            case 45u: { float c = (va.x <= readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx).x)?1:0; res = float3(c,c,c); break; }
            case 46u: { float c = (va.x > readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx).x)?1:0; res = float3(c,c,c); break; }
            case 47u: { float c = (va.x >= readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx).x)?1:0; res = float3(c,c,c); break; }
            case 48u: { float c = (abs(va.x) < 0.5f)?1:0; res = float3(c,c,c); break; }
            case 55u: res = worldToSpaceP(spaceToWorldP(va, (sub >> 4u) & 0xFu, ctx.o2w), sub & 0xFu, ctx.w2o); break;
            case 56u: res = worldToSpaceV(spaceToWorldV(va, (sub >> 4u) & 0xFu, ctx.o2w), sub & 0xFu, ctx.w2o, ctx.P); break;
            case 57u: res = transformSpaceN(va, (sub >> 4u) & 0xFu, sub & 0xFu, ctx.o2w, ctx.w2o); break;
            case 58u: {
                uint dim = sub & 3u;
                bool isCol = (((sub >> 2u) & 1u) != 0u);
                float3 coord = (dim == 1u) ? float3(va.x, 0, 0) : ((dim == 2u) ? float3(va.x, readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx).x, 0) : va);
                res = oslCellNoise3(coord, isCol);
                break;
            }
            case 59u: {
                uint dim = sub & 3u;
                bool isCol = (((sub >> 2u) & 1u) != 0u);
                uint kind = (sub >> 3u) & 7u;
                float3 coord = (dim == 1u) ? float3(va.x, 0, 0) : ((dim == 2u) ? float3(va.x, readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx).x, 0) : va);
                res = oslNoiseEval(coord, dim, kind, isCol);
                break;
            }
            case 60u: {
                int tid = (int)round(va.x);
                if (tid >= 0) {
                    float uC = readLocalOp(ins.b, regs, stg.paramStart, stg.constStart, ov, ctx).x;
                    float vC = readLocalOp(ins.c, regs, stg.paramStart, stg.constStart, ov, ctx).x;
                    float4 s = gTextures[NonUniformResourceIndex(tid)].SampleLevel(gLinearWrap, float2(uC, (sub >= 2u) ? vC : (1.0f - vC)), 0.0f);
                    res = ((sub & 1u) != 0u) ? s.aaa : s.rgb;
                }
                break;
            }
            default: break;
        }
        if (dst < 24u) regs[dst] = res;
    }
    uint rOut = stg.outRegs1 & 0xFFu;
    if (rOut >= 24u) return 1.0f;
    float3 ov3 = regs[rOut];
    return saturate(((stg.flags & 2u) != 0u) ? dot(ov3, float3(0.2126f, 0.7152f, 0.0722f)) : ov3.x);
}

// @@OSL_JIT_FUNCTIONS@@

[numthreads(8, 4, 1)]
void main(uint3 tid : SV_DispatchThreadID, uint3 gtid : SV_GroupThreadID) {
    const uint localIdx = gtid.y * 8u + gtid.x;
    const bool inBounds = (tid.x < gWidth && tid.y < gHeight);
    const bool fastInteractive = ((gSceneFlags & 6u) != 0u);

    uint sampleNum = gSampleIndex;
    uint rng = pcgHash(tid.x + tid.y * 1973u + (gTemporalSeed + sampleNum) * 9277u + 17u);

    float2 jitter;
    if (gUseDlss != 0u && sampleNum == 0u && gSppThisFrame == 1u) {
        jitter = float2(0.5f, 0.5f) + gJitterOffset;
    } else if (sampleNum == 0u) {
        jitter = float2(0.5f, 0.5f);
    } else {
        jitter = frac(float2(0.5f, 0.5f) + float(sampleNum + 1u) * float2(0.7548776662f, 0.5698402910f) + (rand2(rng) - 0.5f) * 0.15f);
    }

    float3 rayOrig = gCamRayOrigin;
    float3 rayDir = gCamFwd;
    bool didHit = false;
    float3 hitPos = float3(0, 0, 0);
    float3 hitShadN = float3(0, 1, 0);
    float3 hitGeomN = float3(0, 1, 0);
    float2 hitUv = float2(0, 0);
    float hitT = 0.0f;
    uint hitMatId = 0u;
    uint hitObjId = 0u;
    float3x4 hitO2W = float3x4(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0);
    float3x4 hitW2O = float3x4(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0);

    if (inBounds) {
        float2 uvScreen = (float2(tid.xy) + jitter) / float2(gWidth, gHeight);
        float2 ndc = float2(uvScreen.x * 2.0f - 1.0f, uvScreen.y * 2.0f - 1.0f);
        float4 pNear = mul(gInvViewProj, float4(ndc, -1.0f, 1.0f));
        float4 pMid  = mul(gInvViewProj, float4(ndc,  0.0f, 1.0f));
        pNear.xyz /= pNear.w;
        pMid.xyz  /= pMid.w;
        rayOrig = pNear.xyz + gCamRayOrigin;
        rayDir = normalize(pMid.xyz - pNear.xyz);

        RayDesc ray;
        ray.Origin = rayOrig;
        ray.Direction = rayDir;
        ray.TMin = 1e-3f;
        ray.TMax = 1e20f;
        const bool opaqueOnly = ((gSceneFlags & 1u) == 0u);
        RayQuery<RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> q;
        q.TraceRayInline(gScene, opaqueOnly ? RAY_FLAG_FORCE_OPAQUE : RAY_FLAG_NONE, 0x01u, ray);
        if (opaqueOnly) {
            q.Proceed();
        } else {
            while (q.Proceed()) {
                if (q.CandidateType() == CANDIDATE_NON_OPAQUE_TRIANGLE) {
                    uint cTriIdx = gInstanceFirstTri[q.CandidateInstanceID()] + q.CandidatePrimitiveIndex();
                    uint cOvr = q.CandidateInstanceContributionToHitGroupIndex();
                    uint cMatId = (cOvr > 0u) ? (cOvr - 1u) : (gTriMatIds[cTriIdx] & 0xFFFFu);
                    RtxMaterial cMat = gMaterials[cMatId];
                    float op = cMat.opacity;
                    if (cMat.opacityTexIdx >= 0) {
                        uint ci0 = gIndices[cTriIdx * 3u + 0u];
                        uint ci1 = gIndices[cTriIdx * 3u + 1u];
                        uint ci2 = gIndices[cTriIdx * 3u + 2u];
                        float2 cb = q.CandidateTriangleBarycentrics();
                        float cb0 = 1.0f - cb.x - cb.y;
                        RtxVertex cv0 = gVertices[ci0], cv1 = gVertices[ci1], cv2 = gVertices[ci2];
                        float2 cuv = cv0.uv * cb0 + cv1.uv * cb.x + cv2.uv * cb.y;
                        if ((cMat.opacityTexIdx & 0x20000000) != 0 && cMat.oslBindingIdx >= 0) {
                            RtxOslBinding cBind = gOslBindings[cMat.oslBindingIdx];
                            if ((cBind.flags & 2u) != 0u && cBind.pad < cBind.stageCount) {
                                OslExecCtx cCtx = (OslExecCtx)0;
                                cCtx.o2w = q.CandidateObjectToWorld3x4();
                                cCtx.w2o = q.CandidateWorldToObject3x4();
                                float3 cp0 = mul(cCtx.o2w, float4(cv0.pos, 1.0f));
                                float3 cp1 = mul(cCtx.o2w, float4(cv1.pos, 1.0f));
                                float3 cp2 = mul(cCtx.o2w, float4(cv2.pos, 1.0f));
                                cCtx.P = cp0 * cb0 + cp1 * cb.x + cp2 * cb.y;
                                float3 cgN = cross(cp1 - cp0, cp2 - cp0);
                                float cgLen = length(cgN);
                                cCtx.Ng = (cgLen > 1e-10f) ? (cgN / cgLen) : float3(0, 1, 0);
                                cCtx.N = cCtx.Ng;
                                cCtx.I = rayDir;
                                cCtx.uv = cuv;
                                op *= evalOslOpacityStageLocal(gOslStages[cBind.stageStart + cBind.pad], cCtx);
                            }
                        } else if ((cMat.opacityTexIdx & 0x40000000) == 0) {
                            op *= saturate(gTextures[NonUniformResourceIndex(cMat.opacityTexIdx)].SampleLevel(gLinearWrap, cuv, 0.0f).r);
                        }
                    }
                    uint opHash = pcgHash((cTriIdx * 668265263u) ^ (gSampleIndex * 26699u) ^ asuint(rayDir.x) ^ (asuint(rayDir.y) * 1973u) ^ (asuint(rayDir.z) * 9277u));
                    float opRand = (float)(opHash & 0x00FFFFFFu) * (1.0f / 16777216.0f);
                    if (op >= 0.995f || (op > 0.005f && opRand < op)) {
                        q.CommitNonOpaqueTriangleHit();
                    }
                }
            }
        }
        if (q.CommittedStatus() == COMMITTED_TRIANGLE_HIT) {
            didHit = true;
            hitT = q.CommittedRayT();
            uint instFirstTri = gInstanceFirstTri[q.CommittedInstanceID()];
            uint triIdx = instFirstTri + q.CommittedPrimitiveIndex();
            uint contrib = q.CommittedInstanceContributionToHitGroupIndex();
            uint packedTri = gTriMatIds[triIdx];
            hitMatId = (contrib > 0u) ? (contrib - 1u) : (packedTri & 0xFFFFu);
            hitObjId = (contrib > 0u) ? 0u : (packedTri >> 16u);

            uint i0 = gIndices[triIdx * 3u + 0u];
            uint i1 = gIndices[triIdx * 3u + 1u];
            uint i2 = gIndices[triIdx * 3u + 2u];
            RtxVertex v0 = gVertices[i0];
            RtxVertex v1 = gVertices[i1];
            RtxVertex v2 = gVertices[i2];
            float2 bary = q.CommittedTriangleBarycentrics();
            float b0 = 1.0f - bary.x - bary.y;

            float3x4 instO2W = q.CommittedObjectToWorld3x4();
            float3x4 instW2O = q.CommittedWorldToObject3x4();
            float3 p0 = mul(instO2W, float4(v0.pos, 1.0f));
            float3 p1 = mul(instO2W, float4(v1.pos, 1.0f));
            float3 p2 = mul(instO2W, float4(v2.pos, 1.0f));
            hitPos = p0 * b0 + p1 * bary.x + p2 * bary.y;

            float3 gN = cross(p1 - p0, p2 - p0);
            float gLen = length(gN);
            hitGeomN = (gLen > 1e-10f) ? (gN / gLen) : float3(0, 1, 0);

            float3 localN = unpackOctNormal(v0.octNormal) * b0 +
                            unpackOctNormal(v1.octNormal) * bary.x +
                            unpackOctNormal(v2.octNormal) * bary.y;
            float3 interpN = float3(
                instW2O[0][0] * localN.x + instW2O[1][0] * localN.y + instW2O[2][0] * localN.z,
                instW2O[0][1] * localN.x + instW2O[1][1] * localN.y + instW2O[2][1] * localN.z,
                instW2O[0][2] * localN.x + instW2O[1][2] * localN.y + instW2O[2][2] * localN.z
            );
            float sLen = length(interpN);
            hitShadN = (sLen > 1e-6f) ? (interpN / sLen) : hitGeomN;

            if (dot(hitGeomN, rayDir) > 0.0f) {
                hitGeomN = -hitGeomN;
                hitShadN = -hitShadN;
            }
            if (dot(hitShadN, hitGeomN) < 0.0f) hitShadN = hitGeomN;
            hitUv = v0.uv * b0 + v1.uv * bary.x + v2.uv * bary.y;

            if (hitObjId > 0u) {
                RtxMat3x4 mw = gObjInvWorld[hitObjId];
                RtxMat3x4 mo = gObjToWorld[hitObjId];
                if (dot(mo.r0.xyz, mo.r0.xyz) + dot(mo.r1.xyz, mo.r1.xyz) + dot(mo.r2.xyz, mo.r2.xyz) > 1e-8f) {
                    hitW2O = float3x4(mw.r0, mw.r1, mw.r2);
                    hitO2W = float3x4(mo.r0, mo.r1, mo.r2);
                } else {
                    hitW2O = instW2O;
                    hitO2W = instO2W;
                }
            } else {
                hitW2O = instW2O;
                hitO2W = instO2W;
            }
        }
    }

    // Store in groupshared for silhouette-safe 2x2 pixel-quad ray differentials (uniform warp sync!)
    gsPosDepth[localIdx] = float4(hitPos, didHit ? hitT : -1.0f);
    gsNormValid[localIdx] = float4(hitShadN, (float)hitObjId);
    gsGeomUv[localIdx] = float4(hitUv.x, hitUv.y, hitGeomN.x, hitGeomN.y);
    gsViewDir[localIdx] = float4(rayDir, hitGeomN.z);
    GroupMemoryBarrierWithGroupSync();

    if (!inBounds) return;
    if (!didHit) {
        gOslOutBaseLit[tid.xy] = float4(0.0f, 0.0f, 0.0f, -1.0f);
        gOslOutNormRough[tid.xy] = float4(0.0f, 0.0f, 0.0f, 0.0f);
        gOslOutEmitMetal[tid.xy] = float4(0.0f, 0.0f, 0.0f, 0.0f);
        return;
    }

    RtxMaterial mat = gMaterials[hitMatId];
    if (mat.oslBindingIdx < 0) {
        gOslOutBaseLit[tid.xy] = float4(0.0f, 0.0f, 0.0f, -1.0f);
        gOslOutNormRough[tid.xy] = float4(0.0f, 0.0f, 0.0f, 0.0f);
        gOslOutEmitMetal[tid.xy] = float4(0.0f, 0.0f, 0.0f, 0.0f);
        return;
    }

    // Compute exact screen-space pixel-quad differentials (with silhouette depth guard)
    uint lxX = gtid.x ^ 1u;
    uint lyY = gtid.y ^ 1u;
    uint idxX = gtid.y * 8u + lxX;
    uint idxY = lyY * 8u + gtid.x;
    float sgnX = ((gtid.x & 1u) == 0u) ? 1.0f : -1.0f;
    float sgnY = ((gtid.y & 1u) == 0u) ? 1.0f : -1.0f;

    float4 pdX = gsPosDepth[idxX];
    float4 pdY = gsPosDepth[idxY];
    bool okX = (pdX.w > 0.0f) && (abs(pdX.w - hitT) < max(hitT * 0.08f, 0.5f));
    bool okY = (pdY.w > 0.0f) && (abs(pdY.w - hitT) < max(hitT * 0.08f, 0.5f));

    float pxStep = max(hitT * (2.0f / max((float)gHeight, 1.0f)), 1e-4f);
    float3 fbX = gCamRight * pxStep;
    fbX -= hitGeomN * dot(fbX, hitGeomN);
    float3 fbY = gCamUp * pxStep;
    fbY -= hitGeomN * dot(fbY, hitGeomN);

    OslExecCtx ctx;
    ctx.P = hitPos;
    ctx.N = hitShadN;
    ctx.Ng = hitGeomN;
    ctx.I = rayDir;
    ctx.uv = hitUv;
    ctx.o2w = hitO2W;
    ctx.w2o = hitW2O;
    ctx.dPdx = okX ? ((pdX.xyz - hitPos) * sgnX) : fbX;
    ctx.dPdy = okY ? ((pdY.xyz - hitPos) * sgnY) : fbY;
    ctx.dNdx = okX ? ((gsNormValid[idxX].xyz - hitShadN) * sgnX) : float3(0, 0, 0);
    ctx.dNdy = okY ? ((gsNormValid[idxY].xyz - hitShadN) * sgnY) : float3(0, 0, 0);
    ctx.dUVdx = okX ? ((gsGeomUv[idxX].xy - hitUv) * sgnX) : float2(1e-3f, 0.0f);
    ctx.dUVdy = okY ? ((gsGeomUv[idxY].xy - hitUv) * sgnY) : float2(0.0f, 1e-3f);
    float3 gnX = float3(gsGeomUv[idxX].zw, gsViewDir[idxX].w);
    float3 gnY = float3(gsGeomUv[idxY].zw, gsViewDir[idxY].w);
    ctx.dNgdx = okX ? ((gnX - hitGeomN) * sgnX) : float3(0, 0, 0);
    ctx.dNgdy = okY ? ((gnY - hitGeomN) * sgnY) : float3(0, 0, 0);
    ctx.dIdx = okX ? ((gsViewDir[idxX].xyz - rayDir) * sgnX) : float3(0, 0, 0);
    ctx.dIdy = okY ? ((gsViewDir[idxY].xyz - rayDir) * sgnY) : float3(0, 0, 0);

    RtxOslBinding bind = gOslBindings[mat.oslBindingIdx];
    // Initialize PBR/Toon channels from material defaults (leave curEmit=0 when OSL does not own base emission,
    // so overlay-only chains preserve evaluateMaterial/evalToonSurface textured emission cleanly!)
    float3 curBase = ((bind.flags & 8u) != 0u) ? float3(1.0f, 1.0f, 1.0f) : mat.baseColor;
    float3 curNormal = hitShadN;
    float curRough = mat.specRoughness;
    float curMetal = mat.metalness;
    float curLitScale = 1.0f;
    float3 curEmit = (((mat.flags & 256u) != 0u) || ((bind.flags & 16u) == 0u)) ? float3(0.0f, 0.0f, 0.0f) : (mat.emissionColor * mat.emissionWeight);

    // Register-only inter-stage bus (up to 4 slots covers all real OSL chains without local-array spill!)
    float3 bus0 = float3(0, 0, 0), bus1 = float3(0, 0, 0), bus2 = float3(0, 0, 0), bus3 = float3(0, 0, 0);

    uint nStages = min(bind.stageCount, 8u);
    bool anySurfaceStage = false;

    [loop]
    for (uint si = 0u; si < nStages; ++si) {
        RtxOslStage stg = gOslStages[bind.stageStart + si];
        if (stg.mode == 3u) continue; // Opacity cutout stage already evaluated during RayQuery!
        anySurfaceStage = true;

        OslParamOverrides ov;
        ov.count = 0u;
        ov.s0 = ov.s1 = ov.s2 = ov.s3 = ov.s4 = ov.s5 = ov.s6 = ov.s7 = 0xFFFFu;
        ov.v0 = ov.v1 = ov.v2 = ov.v3 = ov.v4 = ov.v5 = ov.v6 = ov.v7 = float3(0, 0, 0);

        // Inject inter-stage bus inputs (up to 4)
        uint bIn0 = stg.busInPacked0 & 0xFFFFu;
        uint bIn1 = (stg.busInPacked0 >> 16u) & 0xFFFFu;
        uint bIn2 = stg.busInPacked1 & 0xFFFFu;
        uint bIn3 = (stg.busInPacked1 >> 16u) & 0xFFFFu;
        uint bArr[4] = { bIn0, bIn1, bIn2, bIn3 };
        [unroll]
        for (uint k = 0u; k < 4u; ++k) {
            if (bArr[k] != 0xFFFFu) {
                uint srcBus = bArr[k] & 3u;
                uint dstParam = (bArr[k] >> 8u) & 63u;
                float3 bv = (srcBus == 0u) ? bus0 : ((srcBus == 1u) ? bus1 : ((srcBus == 2u) ? bus2 : bus3));
                addParamOverride(ov, dstParam, bv);
            }
        }

        // Evaluate connected Arnold probe nodes (0=AO, 1=Curvature, 2=Tex2D+Range, 3=Triplanar) into register overrides
        uint nProbes = min(stg.probeCount, 6u);
        [loop]
        for (uint pri = 0u; pri < nProbes; ++pri) {
            RtxOslProbe pr = gOslProbes[stg.probeStart + pri];
            if (pr.targetParamSlot < 64u) {
                float3 pVal = float3(1.0f, 1.0f, 1.0f);
                if (pr.type == 0u) {
                    pVal = evalArnoldAOProbe(pr, hitPos, hitShadN, hitGeomN, hitObjId, hitT, fastInteractive, rng);
                } else if (pr.type == 1u) {
                    pVal = evalArnoldCurvatureProbe(pr, hitPos, hitShadN, hitGeomN, hitObjId, hitT, fastInteractive, rng);
                } else if (pr.type == 2u) {
                    pVal = evalTexture2DProbe(pr, hitUv);
                } else if (pr.type == 3u) {
                    pVal = evalTriplanarProbe(pr, hitPos, hitShadN, hitW2O, hitO2W);
                }
                addParamOverride(ov, pr.targetParamSlot, pVal);
            }
        }

        // Execute general OSL VM bytecode in on-chip SRAM (or native JIT-compiled HLSL when active!)
        // @@OSL_JIT_DISPATCH@@
        runOslVmProgramSram(stg, localIdx, ctx, ov);

        uint rBase  = stg.outRegs0 & 0xFFu;
        uint rNorm  = (stg.outRegs0 >> 8u) & 0xFFu;
        uint rRough = (stg.outRegs0 >> 16u) & 0xFFu;
        uint rMetal = (stg.outRegs0 >> 24u) & 0xFFu;
        uint rMixEm = stg.outRegs1 & 0xFFu;
        uint rBus0  = (stg.outRegs1 >> 8u) & 0xFFu;
        uint rBus1  = (stg.outRegs1 >> 16u) & 0xFFu;
        uint busSlot0 = (stg.outRegs1 >> 24u) & 3u;

        if (rBus0 < MAX_SRAM_REGS) {
            float3 v = gsRegs[rBus0][localIdx];
            if (busSlot0 == 0u) bus0 = v;
            else if (busSlot0 == 1u) bus1 = v;
            else if (busSlot0 == 2u) bus2 = v;
            else bus3 = v;
        }
        if (rBus1 < MAX_SRAM_REGS) {
            float3 v = gsRegs[rBus1][localIdx];
            uint bs1 = (busSlot0 + 1u) & 3u;
            if (bs1 == 0u) bus0 = v;
            else if (bs1 == 1u) bus1 = v;
            else if (bs1 == 2u) bus2 = v;
            else bus3 = v;
        }

        if (stg.mode == 0u) {
            if (rBase < MAX_SRAM_REGS) curBase = max(gsRegs[rBase][localIdx], float3(0, 0, 0));
            if (rNorm < MAX_SRAM_REGS) {
                float3 nOut = gsRegs[rNorm][localIdx];
                if (dot(nOut, nOut) > 1e-4f) {
                    curNormal = normalize(nOut);
                    if (dot(curNormal, hitGeomN) < -0.5f) curNormal = hitShadN;
                }
            }
            if (rRough < MAX_SRAM_REGS) curRough = saturate(gsRegs[rRough][localIdx].x);
            if (rMetal < MAX_SRAM_REGS) curMetal = saturate(gsRegs[rMetal][localIdx].x);
            if (rMixEm < MAX_SRAM_REGS) curEmit = max(gsRegs[rMixEm][localIdx], float3(0, 0, 0)) * mat.emissionWeight;
        } else if (stg.mode == 1u) {
            float cov = 0.0f;
            if (rMixEm < MAX_SRAM_REGS) {
                float3 mv = gsRegs[rMixEm][localIdx];
                cov = ((stg.flags & 2u) != 0u) ? dot(mv, float3(0.2126f, 0.7152f, 0.0722f)) : mv.x;
            }
            cov = saturate(cov);
            float3 ovEmit = stg.overlayColor.rgb * stg.overlayColor.a;
            curLitScale *= (1.0f - cov);
            curEmit = lerp(curEmit, ovEmit, cov);
        } else if (stg.mode == 2u) {
            float cov = 0.0f;
            if (rMixEm < MAX_SRAM_REGS) {
                float3 mv = gsRegs[rMixEm][localIdx];
                cov = ((stg.flags & 2u) != 0u) ? dot(mv, float3(0.2126f, 0.7152f, 0.0722f)) : mv.x;
            }
            cov = saturate(cov);
            curBase = lerp(curBase, stg.overlayColor.rgb, cov);
            curRough = lerp(curRough, stg.overlayPbr.x, cov);
            curMetal = lerp(curMetal, stg.overlayPbr.y, cov);
            curEmit *= (1.0f - cov);
        }
    }

    if (!anySurfaceStage) {
        // Opacity-only OSL binding: let rtx_pathtracer keep full PBR/textured surface evaluation!
        gOslOutBaseLit[tid.xy] = float4(0.0f, 0.0f, 0.0f, -1.0f);
        gOslOutNormRough[tid.xy] = float4(0.0f, 0.0f, 0.0f, 0.0f);
        gOslOutEmitMetal[tid.xy] = float4(0.0f, 0.0f, 0.0f, 0.0f);
        return;
    }

    bool skipShadow = ((bind.flags & 1u) != 0u);
    // Temporal running-mean refinement across static progressive samples 0..7
    // (smooths AO/Curvature probes & sub-pixel AA, then rtx_engine.cpp skips oslPso at 0.00ms for samples >= 8!)
    if (sampleNum > 0u && !fastInteractive) {
        float4 prevBase = gOslOutBaseLit[tid.xy];
        float4 prevNR = gOslOutNormRough[tid.xy];
        if (prevBase.a >= 0.0f && dot(prevNR.xyz, curNormal) > 0.5f) {
            float prevLitScale = (prevBase.a >= 1.5f) ? (prevBase.a - 2.0f) : prevBase.a;
            float4 prevEM = gOslOutEmitMetal[tid.xy];
            float w = 1.0f / (float)(sampleNum + 1u);
            curBase = lerp(prevBase.rgb, curBase, w);
            curLitScale = lerp(prevLitScale, curLitScale, w);
            float3 blendN = lerp(prevNR.xyz, curNormal, w);
            curNormal = (dot(blendN, blendN) > 1e-4f) ? normalize(blendN) : curNormal;
            curRough = lerp(prevNR.a, curRough, w);
            curEmit = lerp(prevEM.rgb, curEmit, w);
            curMetal = lerp(prevEM.a, curMetal, w);
        }
    }

    float packedLitScale = skipShadow ? (curLitScale + 2.0f) : curLitScale;
    gOslOutBaseLit[tid.xy] = float4(curBase, packedLitScale);
    gOslOutNormRough[tid.xy] = float4(curNormal, curRough);
    gOslOutEmitMetal[tid.xy] = float4(curEmit, curMetal);
}
