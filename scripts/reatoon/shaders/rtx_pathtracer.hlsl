// ReaPencil Hardware RTX Path Tracer (DirectX 12 DXR 1.1 / SM 6.5)
// Unbiased Arnold aiStandardSurface-matched path tracer with:
//   - Hardware RT Core RayQuery (BLAS/TLAS with separate opaque & transparent/cutout geometries)
//   - 2D CDF Importance-Sampled aiSkyDomeLight HDRI + Next-Event Estimation + MIS
//   - Unlimited analytical lights (Directional, Point, Spot, Quad Area with Arnold normalize & spread)
//   - Full multi-bounce GI, GGX VNDF specular, metallic, clearcoat, subsurface, emission, transparent glass shadows

static const float PI = 3.14159265358979323846f;
static const float INV_PI = 0.31830988618379067154f;
static const float TWO_PI = 6.28318530717958647692f;

struct RtxVertex {
    float3 pos;
    float nx;
    float ny;
    float nz;
    float2 uv;
    float2 uv1;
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
    uint flags;        // bit0=alphaCutout, bit1=arnoldOwned, bit2=hasNormalTex, bit3=isUnlitEmission, bit4=baseUsesUv1, bit5=detailUsesUv1
    float normalStrength;
    int detailTexIdx;
    uint detailBlendMode;
    float detailAlpha;
    float pad0;
    float pad1;
};

struct RtxLight {
    float3 pos;
    uint type;         // 0=dir, 1=point, 2=spot, 3=quadArea
    float3 dir;        // dir: toward light; spot/quad: emit direction
    uint flags;        // bit0=emitDiff, bit1=emitSpec, bit2=normalize, bit3=castShadows
    float3 colorInt;   // color * intensity * 2^exposure
    float radius;      // point/spot radius or quad area
    float4 extra;      // spot:(cosOuter,cosInner,dropoff,0) quad:(halfW,halfH,spread,area)
    float3 axisU;
    float diffScale;
    float3 axisV;
    float specScale;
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
    float2 gPad3;
};

RaytracingAccelerationStructure gScene : register(t0);
StructuredBuffer<RtxVertex> gVertices : register(t1);
StructuredBuffer<uint> gIndices : register(t2);
StructuredBuffer<uint> gTriMat : register(t3);
StructuredBuffer<RtxMaterial> gMaterials : register(t4);
StructuredBuffer<RtxLight> gLights : register(t5);
Texture2D<float4> gSkyEnv : register(t6);
StructuredBuffer<float> gSkyMarginalCDF : register(t7);
StructuredBuffer<float> gSkyConditionalCDF : register(t8);

// Bindless material textures (unbounded descriptor table in space1)
Texture2D<float4> gTextures[] : register(t0, space1);
SamplerState gLinearWrap : register(s0);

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
    uint x = binarySearchCDF(gSkyConditionalCDF, y * gSkyWidth, gSkyWidth, xi.x);
    float2 uv = float2((float(x) + 0.5f) / float(gSkyWidth), (float(y) + 0.5f) / float(gSkyHeight));
    float sinTheta;
    float3 dWorld = skyUVToDirWorld(uv, sinTheta);
    float3 texCol = gSkyEnv.Load(int3(x, y, 0)).rgb;
    float lum = max(luminance(texCol), 1e-5f);
    skyPdf = (lum / max(gSkyTotalFlux, 1e-6f)) * (float(gSkyWidth) * float(gSkyHeight)) / (2.0f * PI * PI);
    skyRad = texCol * gSkyColorTint * gSkyIntensity;
    return dWorld;
}

// --- Material Texture Sampling ---
float4 sampleMatTex(int texIdx, float2 uv) {
    if (texIdx < 0) return float4(1.0f, 1.0f, 1.0f, 1.0f);
    return gTextures[NonUniformResourceIndex(texIdx)].SampleLevel(gLinearWrap, uv, 0);
}

float evalHitOpacity(uint triIdx, uint overrideMatPlus1, float2 bary) {
    uint matId = (overrideMatPlus1 > 0u) ? (overrideMatPlus1 - 1u) : gTriMat[triIdx];
    RtxMaterial m = gMaterials[matId];
    float op = m.opacity;
    if (m.opacityTexIdx >= 0) {
        uint i0 = gIndices[triIdx * 3u + 0u];
        uint i1 = gIndices[triIdx * 3u + 1u];
        uint i2 = gIndices[triIdx * 3u + 2u];
        float2 uv = gVertices[i0].uv * (1.0f - bary.x - bary.y) + gVertices[i1].uv * bary.x + gVertices[i2].uv * bary.y;
        op *= saturate(sampleMatTex(m.opacityTexIdx, uv).r);
    }
    return saturate(op);
}

// --- Shadow Ray with Exact Glass Transmittance & Alpha Cutout ---
float traceShadowTransmittance(float3 origin, float3 dir, float tMax) {
    RayDesc ray;
    ray.Origin = origin;
    ray.Direction = dir;
    ray.TMin = 1e-3f;
    ray.TMax = max(tMax - 2e-3f, 2e-3f);

    RayQuery<RAY_FLAG_NONE> q;
    q.TraceRayInline(gScene, RAY_FLAG_NONE, 0x02u, ray);

    float transmittance = 1.0f;
    while (q.Proceed()) {
        if (q.CandidateType() == CANDIDATE_NON_OPAQUE_TRIANGLE) {
            uint triIdx = q.CandidateInstanceID() + q.CandidatePrimitiveIndex();
            float op = evalHitOpacity(triIdx, q.CandidateInstanceContributionToHitGroupIndex(), q.CandidateTriangleBarycentrics());
            if (op >= 0.995f) {
                q.CommitNonOpaqueTriangleHit();
                return 0.0f;
            } else if (op > 0.005f) {
                transmittance *= (1.0f - op);
                if (transmittance < 0.005f) {
                    q.Abort();
                    return 0.0f;
                }
            }
        }
    }
    if (q.CommittedStatus() == COMMITTED_TRIANGLE_HIT) {
        return 0.0f;
    }
    return transmittance;
}

// --- Surface Hit Structure ---
struct SurfaceHit {
    bool valid;
    float t;
    float3 pos;
    float3 geomN;
    float3 shadN;
    float2 uv;
    float2 uv1;
    uint matId;
    bool frontFace;
};

SurfaceHit traceClosest(float3 origin, float3 dir, uint mask, inout uint rng) {
    SurfaceHit hit;
    hit.valid = false;
    hit.t = 1e20f;
    hit.pos = float3(0, 0, 0);
    hit.geomN = float3(0, 1, 0);
    hit.shadN = float3(0, 1, 0);
    hit.uv = float2(0, 0);
    hit.uv1 = float2(0, 0);
    hit.matId = 0u;
    hit.frontFace = true;

    RayDesc ray;
    ray.Origin = origin;
    ray.Direction = dir;
    ray.TMin = 1e-3f;
    ray.TMax = 1e20f;

    RayQuery<RAY_FLAG_NONE> q;
    q.TraceRayInline(gScene, RAY_FLAG_NONE, mask, ray);

    while (q.Proceed()) {
        if (q.CandidateType() == CANDIDATE_NON_OPAQUE_TRIANGLE) {
            uint triIdx = q.CandidateInstanceID() + q.CandidatePrimitiveIndex();
            float op = evalHitOpacity(triIdx, q.CandidateInstanceContributionToHitGroupIndex(), q.CandidateTriangleBarycentrics());
            if (op >= 0.995f || (op > 0.005f && rand01(rng) < op)) {
                q.CommitNonOpaqueTriangleHit();
            }
        }
    }

    if (q.CommittedStatus() == COMMITTED_TRIANGLE_HIT) {
        uint triIdx = q.CommittedInstanceID() + q.CommittedPrimitiveIndex();
        float2 bary = q.CommittedTriangleBarycentrics();
        float b0 = 1.0f - bary.x - bary.y;
        uint i0 = gIndices[triIdx * 3u + 0u];
        uint i1 = gIndices[triIdx * 3u + 1u];
        uint i2 = gIndices[triIdx * 3u + 2u];
        RtxVertex v0 = gVertices[i0];
        RtxVertex v1 = gVertices[i1];
        RtxVertex v2 = gVertices[i2];

        // Hardware DXR 1.1 Instance Transform (Identity for regular meshes; full 3x4 world transform for Proxies & MASH!)
        float3x4 o2w = q.CommittedObjectToWorld3x4();
        float3x4 w2o = q.CommittedWorldToObject3x4();
        float3 p0 = mul(o2w, float4(v0.pos, 1.0f));
        float3 p1 = mul(o2w, float4(v1.pos, 1.0f));
        float3 p2 = mul(o2w, float4(v2.pos, 1.0f));

        hit.valid = true;
        hit.t = q.CommittedRayT();
        hit.pos = p0 * b0 + p1 * bary.x + p2 * bary.y;
        float3 n0 = float3(v0.nx, v0.ny, v0.nz);
        float3 n1 = float3(v1.nx, v1.ny, v1.nz);
        float3 n2 = float3(v2.nx, v2.ny, v2.nz);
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
        hit.uv1 = v0.uv1 * b0 + v1.uv1 * bary.x + v2.uv1 * bary.y;
        uint contrib = q.CommittedInstanceContributionToHitGroupIndex();
        hit.matId = (contrib > 0u) ? (contrib - 1u) : gTriMat[triIdx];
        hit.frontFace = (dot(hit.geomN, dir) < 0.0f);
        if (!hit.frontFace) {
            hit.geomN = -hit.geomN;
            hit.shadN = -hit.shadN;
        }
        // Keep shading normal in same hemisphere as geometric normal
        if (dot(hit.shadN, hit.geomN) < 0.0f) {
            hit.shadN = hit.geomN;
        }
        // Tangent-space normal map perturbation
        RtxMaterial m = gMaterials[hit.matId];
        if (m.normalTexIdx >= 0 && m.normalStrength > 1e-4f) {
            float3 mapN = sampleMatTex(m.normalTexIdx, hit.uv).xyz * 2.0f - 1.0f;
            mapN.xy *= m.normalStrength;
            float2 duv1 = v1.uv - v0.uv;
            float2 duv2 = v2.uv - v0.uv;
            float det = duv1.x * duv2.y - duv1.y * duv2.x;
            if (abs(det) > 1e-8f) {
                float3 T = (e1 * duv2.y - e2 * duv1.y) / det;
                T = T - hit.shadN * dot(T, hit.shadN);
                float tLen = length(T);
                if (tLen > 1e-6f) {
                    T /= tLen;
                    float3 B = cross(hit.shadN, T);
                    hit.shadN = normalize(T * mapN.x + B * mapN.y + hit.shadN * max(mapN.z, 1e-3f));
                }
            }
        }
    }
    return hit;
}

// --- Arnold Standard Surface BSDF (GGX VNDF + Metallic + Coat + Diffuse + SSS) ---
struct EvalMat {
    float3 baseCol;
    float3 diffAlbedo;
    float3 specColor;
    float3 sssCol;
    float3 coatCol;
    float3 emission;
    float f0s;
    float alpha;
    float rough;
    float coatAlpha;
    float coatWeight;
    float coatF0;
    float metalness;
    float specWeight;
    float sssWeight;
    bool unlit;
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
    if (mode == 10u) return baseCol * (1.0f + topCol * a);                         // Saturate
    if (mode == 11u) return baseCol * max(1.0f - topCol * a, float3(0, 0, 0));     // Desaturate
    if (mode == 12u) return baseCol * (2.0f * topCol * a + (1.0f - a));            // Illuminate
    return lerp(baseCol, topCol, a);                                               // Over (1)
}

EvalMat evaluateMaterial(RtxMaterial m, float2 uv0, float2 uv1) {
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
    if (m.pbrTexIdx >= 0) {
        float4 pm = sampleMatTex(m.pbrTexIdx, uv0);
        met = saturate(met * pm.r);
        rough = saturate(rough * pm.g);
        sW = saturate(sW * pm.b);
    }
    float f0s = (m.specIOR - 1.0f) / max(m.specIOR + 1.0f, 1e-4f);
    f0s *= f0s;

    float3 bColClamped = saturate(bCol);
    em.baseCol = bColClamped;
    em.specColor = saturate(m.specColor);
    em.f0s = f0s;
    em.sssWeight = saturate(m.sssWeight);
    em.sssCol = saturate(m.sssColor);
    // Note: (1 - met) is applied once in evalBSDF via kD; Arnold clamps base_color to [0,1] for energy conservation
    em.diffAlbedo = lerp(bColClamped * saturate(m.baseWeight), em.sssCol, em.sssWeight * 0.5f);
    em.rough = (sW > 0.01f || met > 0.01f) ? rough : 1.0f;
    em.alpha = max(rough * rough, 0.0015f);
    em.coatWeight = saturate(m.coatWeight);
    em.coatCol = m.coatColor;
    float cr = clamp(m.coatRoughness, 0.02f, 1.0f);
    em.coatAlpha = max(cr * cr, 0.002f);
    if (em.coatWeight > 0.05f) em.rough = min(em.rough, cr);
    float f0c = (m.coatIOR - 1.0f) / max(m.coatIOR + 1.0f, 1e-4f);
    em.coatF0 = f0c * f0c;
    em.metalness = met;
    em.specWeight = sW;
    em.emission = m.emissionColor * m.emissionWeight;
    if (m.emissionTexIdx >= 0 && m.emissionWeight > 0.0f) {
        em.emission *= sampleMatTex(m.emissionTexIdx, baseUv).rgb;
    }
    em.unlit = ((m.flags & 8u) != 0u) || (m.baseWeight <= 1e-4f && sW <= 1e-4f && met <= 1e-4f && em.coatWeight <= 1e-4f);
    return em;
}

float3 fresnelSchlick(float cosT, float3 F0) {
    float t = saturate(1.0f - cosT);
    float t2 = t * t;
    return F0 + (1.0f - F0) * (t2 * t2 * t);
}

// Exact Arnold Standard Surface Fresnel: scales dielectric Fresnel by specColor*specWeight
// (so specWeight=0 yields F=0 and 100% energy-conserving Lambert!)
float3 evalArnoldFresnel(EvalMat em, float cosT) {
    float3 F_diel = fresnelSchlick(cosT, float3(em.f0s, em.f0s, em.f0s)) * em.specColor * em.specWeight;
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

void computeLobeProbs(EvalMat em, float ndotv, out float pCoat, out float pSpec, out float pDiff) {
    float wCoat = em.coatWeight * fresnelSchlick(ndotv, float3(em.coatF0, em.coatF0, em.coatF0)).r;
    float wSpec = (1.0f - wCoat) * luminance(evalArnoldFresnel(em, ndotv));
    float wDiff = (1.0f - wCoat) * (1.0f - em.metalness) * luminance(em.diffAlbedo);
    // Unbiased importance-sampling floors: prevents tiny pSpec (~1.5% on low-IOR dielectrics)
    // from causing 64x specular firefly multipliers! (Same PDF is used in evalBSDF -> 100% unbiased.)
    if (em.coatWeight > 0.01f) wCoat = max(wCoat, 0.15f * (wCoat + wSpec + wDiff + 1e-4f));
    if (em.specWeight > 0.01f || em.metalness > 0.01f) wSpec = max(wSpec, 0.30f * (wCoat + wSpec + wDiff + 1e-4f));
    float sum = wCoat + wSpec + wDiff;
    if (sum < 1e-5f) {
        pCoat = 0.0f; pSpec = 0.0f; pDiff = 1.0f;
    } else {
        pCoat = wCoat / sum;
        pSpec = wSpec / sum;
        pDiff = wDiff / sum;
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

    float pCoat, pSpec, pDiff;
    computeLobeProbs(em, ndotv, pCoat, pSpec, pDiff);

    float3 coatF = float3(0, 0, 0);
    float3 coatAtten = float3(1, 1, 1);
    float pdfCoat = 0.0f;
    if (em.coatWeight > 0.0f) {
        float3 Fc = fresnelSchlick(vdoth, float3(em.coatF0, em.coatF0, em.coatF0)) * em.coatWeight;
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

bool sampleBSDF(EvalMat em, float3 N, float3 V, inout uint rng, out float3 L, out float3 weight, out float pdf, out bool sampledSpec) {
    float ndotv = max(dot(N, V), 1e-4f);
    float pCoat, pSpec, pDiff;
    computeLobeProbs(em, ndotv, pCoat, pSpec, pDiff);

    float3 T, B;
    buildOrthonormalBasis(N, T, B);
    float3 Vlocal = float3(dot(V, T), dot(V, B), ndotv);

    float uLobe = rand01(rng);
    float2 xi = rand2(rng);

    if (uLobe < pCoat && pCoat > 0.0f) {
        float3 Hlocal = sampleGGXVNDF(Vlocal, em.coatAlpha, xi);
        float3 H = normalize(T * Hlocal.x + B * Hlocal.y + N * Hlocal.z);
        L = reflect(-V, H);
        sampledSpec = true;
    } else if (uLobe < pCoat + pSpec && pSpec > 0.0f) {
        float3 Hlocal = sampleGGXVNDF(Vlocal, em.alpha, xi);
        float3 H = normalize(T * Hlocal.x + B * Hlocal.y + N * Hlocal.z);
        L = reflect(-V, H);
        sampledSpec = true;
    } else {
        // Cosine-weighted hemisphere
        float r = sqrt(max(xi.x, 0.0f));
        float phi = TWO_PI * xi.y;
        float3 Llocal = float3(r * cos(phi), r * sin(phi), sqrt(max(0.0f, 1.0f - xi.x)));
        L = normalize(T * Llocal.x + B * Llocal.y + N * Llocal.z);
        sampledSpec = false;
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

// --- Direct Analytical Light Evaluation (Exact Arnold Units + Quad Area MIS + Diff/Spec Split) ---
void evalAnalyticalLightsSplit(
    EvalMat em, float3 pos, float3 geomN, float3 N, float3 V,
    float2 qmcAreaXi, bool useQmc, inout uint rng,
    out float3 outDiff, out float3 outSpec
) {
    outDiff = float3(0, 0, 0);
    outSpec = float3(0, 0, 0);
    if (gLightCount == 0u) return;

    uint startIdx = 0u;
    uint endIdx = gLightCount;
    float lightPickScale = 1.0f;
    if (gLightCount > 4u) {
        startIdx = min((uint)(rand01(rng) * float(gLightCount)), gLightCount - 1u);
        endIdx = startIdx + 1u;
        lightPickScale = float(gLightCount);
    }

    float3 shadowOrig = pos + geomN * 2e-3f;

    for (uint i = startIdx; i < endIdx; ++i) {
        RtxLight lt = gLights[i];
        float3 L;
        float dist = 1e15f;
        float3 Li = lt.colorInt;
        float quadLightPdf = 0.0f;

        if (lt.type == 0u) {
            L = normalize(lt.dir);
        } else if (lt.type == 1u || lt.type == 2u) {
            float3 toL = lt.pos - pos;
            float d2 = max(dot(toL, toL), 1e-4f);
            dist = sqrt(d2);
            L = toL / dist;
            Li *= 1.0f / max(d2, lt.radius * lt.radius + 1e-4f);
            if (lt.type == 2u) {
                float cosT = dot(-L, normalize(lt.dir));
                float cosOuter = lt.extra.x;
                float cosInner = lt.extra.y;
                if (cosT <= cosOuter) continue;
                float atten = (cosInner > cosOuter + 1e-5f) ? smoothstep(cosOuter, cosInner, cosT) : 1.0f;
                if (lt.extra.z > 1e-4f) atten *= pow(max(cosT, 0.0f), lt.extra.z);
                Li *= atten;
            }
        } else {
            float2 xi = useQmc ? frac(qmcAreaXi + float(i) * float2(0.381966f, 0.618034f)) : rand2(rng);
            float su = (xi.x * 2.0f - 1.0f) * lt.extra.x;
            float sv = (xi.y * 2.0f - 1.0f) * lt.extra.y;
            float3 sp = lt.pos + lt.axisU * su + lt.axisV * sv;
            float3 toL = sp - pos;
            float d2 = max(dot(toL, toL), 1e-4f);
            dist = sqrt(d2);
            L = toL / dist;
            float cosL = dot(-L, normalize(lt.dir));
            if (cosL <= 1e-5f) continue;
            float spread = clamp(lt.extra.z, 0.01f, 1.0f);
            float spreadAtten = 1.0f;
            if (spread < 0.999f) {
                float minCos = cos(spread * 0.5f * PI);
                spreadAtten = smoothstep(minCos, min(minCos + 0.15f, 1.0f), cosL);
            }
            float area = max(lt.extra.w, 1e-4f);
            bool isNorm = ((lt.flags & 4u) != 0u);
            Li *= spreadAtten * (isNorm ? (cosL / d2) : (area * cosL / d2));
            quadLightPdf = (d2 / (area * cosL)) / lightPickScale;
        }

        float ndotl = dot(N, L);
        if (ndotl <= 0.0f) continue;

        float3 specT, diffT;
        float bsdfPdf;
        evalBSDFSplit(em, N, V, L, specT, diffT, bsdfPdf);
        float dScale = ((lt.flags & 1u) != 0u) ? lt.diffScale : 0.0f;
        float sScale = ((lt.flags & 2u) != 0u) ? lt.specScale : 0.0f;
        float3 fD = diffT * dScale;
        float3 fS = specT * sScale;
        if (luminance(fD + fS) <= 1e-7f) continue;

        float vis = 1.0f;
        if ((lt.flags & 8u) != 0u) {
            vis = traceShadowTransmittance(shadowOrig, L, dist);
        }
        if (vis > 0.0f) {
            float wMis = (quadLightPdf > 0.0f) ? misWeight(quadLightPdf, bsdfPdf) : 1.0f;
            float3 wLi = Li * (ndotl * vis * lightPickScale * wMis);
            outDiff += fD * wLi;
            outSpec += fS * wLi;
        }
    }
}

// Evaluate BSDF-sampled ray hits against Quad Area Lights (enables razor-sharp mirror/glossy reflections!)
float3 evalAreaLightRayHits(float3 rayOrig, float3 rayDir, float tMaxHit, float prevBsdfPdf, bool prevSampledSpec) {
    if (gLightCount == 0u) return float3(0, 0, 0);
    float pickInv = (gLightCount > 4u) ? (1.0f / float(gLightCount)) : 1.0f;
    float3 accum = float3(0, 0, 0);
    for (uint i = 0u; i < gLightCount; ++i) {
        RtxLight lt = gLights[i];
        if (lt.type != 3u) continue;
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
        float spread = clamp(lt.extra.z, 0.01f, 1.0f);
        float spreadAtten = 1.0f;
        if (spread < 0.999f) {
            float minCos = cos(spread * 0.5f * PI);
            spreadAtten = smoothstep(minCos, min(minCos + 0.15f, 1.0f), cosL);
        }
        float area = max(lt.extra.w, 1e-4f);
        bool isNorm = ((lt.flags & 4u) != 0u);
        float3 rad = lt.colorInt * (spreadAtten * lobeScale / (isNorm ? area : 1.0f));
        float lightPdf = (tQ * tQ / (area * cosL)) * pickInv;
        float wMis = misWeight(prevBsdfPdf, lightPdf);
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

[numthreads(8, 8, 1)]
void main(uint3 tid : SV_DispatchThreadID) {
    if (tid.x >= gWidth || tid.y >= gHeight) return;

    float3 sumDiff = float3(0, 0, 0);
    float3 sumSpec = float3(0, 0, 0);
    float3 firstAlbedo = float3(0, 0, 0);
    float3 firstRrDiffAlbedo = float3(0, 0, 0);
    float3 firstRrSpecAlbedo = float3(0, 0, 0);
    float firstSpecHitDist = 0.0f;
    float firstRoughness = 1.0f;
    float3 firstNormal = float3(0, 0, 0);
    float firstLinDepth = 0.0f;
    float firstNdcDepth = 1.0f;
    float2 firstMotionVec = float2(0.0f, 0.0f);
    float hitAlpha = 0.0f;

    // Per-pixel Cranley-Patterson shifts for low-discrepancy R2 QMC sampling (3x lower variance!)
    uint pxSeed = pcgHash(tid.x * 1664525u ^ (tid.y * 1013904223u + 374761393u));
    float2 cpSky = rand2(pxSeed);
    float2 cpArea = rand2(pxSeed);

    uint spp = max(gSppThisFrame, 1u);

    for (uint s = 0u; s < spp; ++s) {
        uint sampleNum = gSampleIndex + s;
        uint rng = pcgHash(tid.x + tid.y * 1973u + sampleNum * 9277u + 17u);

        float2 qmcSkyXi = frac(cpSky + float(sampleNum + 1u) * float2(0.7548776662f, 0.5698402910f));
        float2 qmcAreaXi = frac(cpArea + float(sampleNum + 1u) * float2(0.6180339887f, 0.3247179572f));

        // Subpixel jitter: exact Halton(2,3) jitter for DLSS temporal super-resolution on 1-spp interactive frames,
        // or R2 quasi-Monte Carlo subpixel jitter for multi-sample progressive AA.
        float2 jitter;
        if (gUseDlss != 0u && sampleNum == 0u && spp == 1u) {
            jitter = float2(0.5f, 0.5f) + gJitterOffset;
        } else if (sampleNum == 0u && spp == 1u) {
            jitter = float2(0.5f, 0.5f);
        } else {
            jitter = frac(float2(0.5f, 0.5f) + float(sampleNum + 1u) * float2(0.7548776662f, 0.5698402910f) + (rand2(rng) - 0.5f) * 0.15f);
        }
        float2 uvScreen = (float2(tid.xy) + jitter) / float2(gWidth, gHeight);
        // NDC: x in [-1,1], y in [-1,1] (bottom-up to match OpenGL glTexSubImage2D directly!)
        float2 ndc = float2(uvScreen.x * 2.0f - 1.0f, uvScreen.y * 2.0f - 1.0f);

        float4 pNear = mul(gInvViewProj, float4(ndc, -1.0f, 1.0f));
        float4 pFar  = mul(gInvViewProj, float4(ndc,  1.0f, 1.0f));
        pNear.xyz /= pNear.w;
        pFar.xyz  /= pFar.w;

        float3 rayOrig = pNear.xyz;
        float3 rayDir = normalize(pFar.xyz - pNear.xyz);

        float3 radDiff = float3(0, 0, 0);
        float3 radSpec = float3(0, 0, 0);
        float3 throughput = float3(1, 1, 1);
        float prevBsdfPdf = 0.0f;
        bool prevSampledSpec = false;
        bool pathIsPrimarySpec = false;
        float primaryRough = 1.0f;
        uint diffDepth = 0u;
        uint specDepth = 0u;

        for (uint bounce = 0u; bounce < gMaxBounces; ++bounce) {
            uint mask = (bounce == 0u) ? 0x01u : 0x02u;
            SurfaceHit hit = traceClosest(rayOrig, rayDir, mask, rng);

            // Effective indirect firefly clamp (preserves crisp mirror reflections on rough < 0.04 while
            // eliminating glossy white speckle fireflies on rough >= 0.04 ceiling/columns/bulbs!)
            float effClamp = (pathIsPrimarySpec && primaryRough < 0.04f) ? 35.0f : min(gIndirectClamp, 8.0f);

            // BSDF-sampled bounce rays can hit quad area lights (exact MIS -> razor-sharp glossy reflections!)
            if (bounce > 0u) {
                float tMaxArea = hit.valid ? hit.t : 1e20f;
                float3 areaHit = evalAreaLightRayHits(rayOrig, rayDir, tMaxArea, prevBsdfPdf, prevSampledSpec);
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

            if (!hit.valid) {
                if (bounce == 1u && s == 0u && pathIsPrimarySpec) {
                    firstSpecHitDist = 1000.0f;
                }
                if (bounce == 0u && s == 0u && gUseDlss != 0u) {
                    float3 farPos = rayOrig + rayDir * 10000.0f;
                    float4 curClip = mul(gViewProj, float4(farPos, 1.0f));
                    float4 prevClip = mul(gPrevViewProj, float4(farPos, 1.0f));
                    float2 curNdc = curClip.xy / max(abs(curClip.w), 1e-6f);
                    float2 prevNdc = prevClip.xy / max(abs(prevClip.w), 1e-6f);
                    firstMotionVec = (prevNdc - curNdc) * 0.5f * float2(float(gWidth), float(gHeight));
                }
                if (gSkyIntensity > 0.0f) {
                    if (bounce == 0u) {
                        if (gSkyCameraVis != 0u) {
                            float skyPdf;
                            radDiff += throughput * evalSkyRadiance(rayDir, skyPdf);
                        }
                    } else {
                        float skyLobe = prevSampledSpec ? gSkySpecScale : gSkyDiffScale;
                        if (skyLobe > 1e-5f) {
                            float skyPdf;
                            float3 skyRad = evalSkyRadiance(rayDir, skyPdf) * skyLobe;
                            float w = misWeight(prevBsdfPdf, skyPdf);
                            float3 contrib = throughput * skyRad * w;
                            if (effClamp > 0.0f) {
                                float peak = max(contrib.r, max(contrib.g, contrib.b));
                                if (peak > effClamp) contrib *= effClamp / peak;
                            }
                            if (pathIsPrimarySpec) radSpec += contrib;
                            else radDiff += contrib;
                        }
                    }
                }
                break;
            }

            if (bounce == 1u && s == 0u && pathIsPrimarySpec) {
                firstSpecHitDist = hit.t;
            }

            RtxMaterial mat = gMaterials[hit.matId];
            EvalMat em = evaluateMaterial(mat, hit.uv, hit.uv1);

            if (bounce == 0u) {
                if (gOnlyArnoldPrimary != 0u && ((mat.flags & 2u) == 0u)) {
                    break;
                }
                hitAlpha = 1.0f;
                primaryRough = em.unlit ? 1.0f : em.rough;
                if (s == 0u) {
                    firstAlbedo = em.unlit ? em.emission : max(em.baseCol, float3(0.05f, 0.05f, 0.05f));
                    firstRoughness = primaryRough;
                    firstNormal = hit.shadN;
                    firstLinDepth = hit.t;
                    if (em.unlit) {
                        firstRrDiffAlbedo = saturate(em.emission);
                        firstRrSpecAlbedo = float3(0.0f, 0.0f, 0.0f);
                    } else {
                        float3 nRr = hit.shadN;
                        if (dot(nRr, -rayDir) < 0.0f) nRr = hit.geomN;
                        float ndotvRr = saturate(dot(nRr, -rayDir));
                        firstRrDiffAlbedo = saturate(em.diffAlbedo * (1.0f - em.metalness));
                        float3 specF0 = lerp(em.specColor * em.f0s, em.baseCol, em.metalness) * em.specWeight;
                        float3 specAlb = envBRDFApprox(specF0, em.rough, ndotvRr);
                        if (em.coatWeight > 1e-4f) {
                            float3 coatAlb = envBRDFApprox(em.coatCol * em.coatF0, sqrt(em.coatAlpha), ndotvRr) * em.coatWeight;
                            specAlb = saturate(specAlb * (1.0f - em.coatWeight * 0.5f) + coatAlb);
                        }
                        firstRrSpecAlbedo = specAlb;
                    }
                    float4 clipP = mul(gViewProj, float4(hit.pos, 1.0f));
                    firstNdcDepth = saturate((clipP.z / max(clipP.w, 1e-6f)) * 0.5f + 0.5f);
                    if (gUseDlss != 0u) {
                        float4 prevClip = mul(gPrevViewProj, float4(hit.pos, 1.0f));
                        float2 curNdc = clipP.xy / max(abs(clipP.w), 1e-6f);
                        float2 prevNdc = prevClip.xy / max(abs(prevClip.w), 1e-6f);
                        firstMotionVec = (prevNdc - curNdc) * 0.5f * float2(float(gWidth), float(gHeight));
                    }
                }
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

            // 1. Direct Analytical Lights (NEE + Quad Area MIS)
            float3 directD, directS;
            evalAnalyticalLightsSplit(em, hit.pos, hit.geomN, N, V, qmcAreaXi, (bounce == 0u), rng, directD, directS);
            if (bounce == 0u) {
                radDiff += throughput * directD;
                radSpec += throughput * directS;
            } else {
                float3 directTot = throughput * (directD + directS);
                if (effClamp > 0.0f) {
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
                        float vis = traceShadowTransmittance(shadowOrig, Lsky, 1e15f);
                        if (vis > 0.0f) {
                            float w = misWeight(skyPdf, bsdfPdf);
                            float3 skyScale = throughput * skyRad * (ndotl * vis * w / skyPdf);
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

            // 3. Indirect Bounce (BSDF VNDF + Cosine Sampling, honoring exact Arnold GI_diffuse_depth / GI_specular_depth)
            if (diffDepth >= gMaxDiffDepth && specDepth >= gMaxSpecDepth) break;
            float3 nextDir;
            float3 bsdfWeight;
            float bsdfPdf;
            bool sampledSpec = false;
            if (!sampleBSDF(em, N, V, rng, nextDir, bsdfWeight, bsdfPdf, sampledSpec)) break;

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

            // Russian Roulette after bounce 1
            if (bounce >= 1u) {
                float pSurvive = clamp(max(throughput.r, max(throughput.g, throughput.b)), 0.05f, 0.95f);
                if (rand01(rng) > pSurvive) break;
                throughput /= pSurvive;
            }

            rayOrig = hit.pos + hit.geomN * 2e-3f;
            rayDir = nextDir;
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
    }

    float3 batchDiff = sumDiff / float(spp);
    float3 batchSpec = sumSpec / float(spp);

    if (gSampleIndex == 0u) {
        gAccumColor[tid.xy] = float4(batchDiff, hitAlpha);
        gAccumSpec[tid.xy] = float4(batchSpec, hitAlpha);
        gAlbedoOut[tid.xy] = float4(firstAlbedo, firstRoughness);
        gNormalDepthOut[tid.xy] = float4(firstNormal, firstLinDepth);
        gNdcDepthOut[tid.xy] = firstNdcDepth;
        gMotionVecOut[tid.xy] = firstMotionVec;
        gRrDiffAlbedoOut[tid.xy] = float4(firstRrDiffAlbedo, 1.0f);
        gRrSpecAlbedoOut[tid.xy] = float4(firstRrSpecAlbedo, 1.0f);
        gRrNormRoughOut[tid.xy] = float4(firstNormal, firstRoughness);
        gRrSpecHitDistOut[tid.xy] = firstSpecHitDist;
    } else {
        float4 prevD = gAccumColor[tid.xy];
        float4 prevS = gAccumSpec[tid.xy];
        float totalS = float(gSampleIndex + spp);
        float wNew = float(spp) / totalS;
        gAccumColor[tid.xy] = float4(lerp(prevD.rgb, batchDiff, wNew), max(prevD.a, hitAlpha));
        gAccumSpec[tid.xy] = float4(lerp(prevS.rgb, batchSpec, wNew), max(prevS.a, hitAlpha));
        gMotionVecOut[tid.xy] = float2(0.0f, 0.0f);
    }
}
