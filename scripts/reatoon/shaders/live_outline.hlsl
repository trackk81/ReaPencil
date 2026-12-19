// ReaPencil Live Viewer Multi-Set Brush Outer Outline (DXR 1.1 Inline RayQuery + GPU JFA + Linear-Depth Occlusion + Distance Scale)
// Matches viewport_preview_toon.cpp (BSOutline.dll coverage math) 1:1 in DirectX 12.

cbuffer OutlineCB : register(b0) {
    float4x4 invVP;       // [0..15]
    float3 eye;           // [16..18]
    float farPlane;       // [19]
    float3 camFwd;        // [20..22]
    float orthoWidth;     // [23]  >0 = orthographic width; <=0 = perspective
    uint width;           // [24]
    uint height;          // [25]
    uint stage;           // [26]  0=TraceMask, 1=SeedInit, 2=JfaStep, 3=Composite, 4=ClearAccum
    uint stepOrBit;       // [27]  stage1: setBit (1u<<si), stage2: jfaStep
    uint scope;           // [28]  0=selected targets, 1=all visible objects
    uint passes;          // [29]  1..5
    uint seedEff;         // [30]
    uint depthOcclude;    // [31]  1=occlude behind closer objects, 0=off
    float olWidth;        // [32]
    float olOffset;       // [33]
    float olOpacity;      // [34]
    float olSpacing;      // [35]
    float olWobble;       // [36]
    float olBreaks;       // [37]
    float olReach;        // [38]
    float olDistScaleOn;  // [39]
    float olRefDist;      // [40]
    float3 olColor;       // [41..43]
};

RaytracingAccelerationStructure scene : register(t0);
StructuredBuffer<uint> firstTri : register(t1);
StructuredBuffer<uint> materials : register(t2);
StructuredBuffer<uint> objSetMasks : register(t3);
StructuredBuffer<float4> jfaSrc : register(t4);
StructuredBuffer<uint2> hitSrc : register(t5);

RWStructuredBuffer<uint2> hitDst : register(u0);
RWStructuredBuffer<float4> jfaDst : register(u1);
RWStructuredBuffer<float4> accumDst : register(u2);

static const uint kMissObj = 0xFFFFFFFFu;

bool isInSet(uint objId) {
    if (objId == kMissObj) return false;
    if (scope != 0u) return true;
    return (objId < 65536u) && ((objSetMasks[objId] & stepOrBit) != 0u);
}

float rpOlRand01(int x, int y, uint seed) {
    uint v = (uint(x) * 0x8da6b343u) ^ (uint(y) * 0xd8163841u) ^ (seed * 0xcb1ab31fu);
    v ^= v >> 16u; v *= 0x7feb352du;
    v ^= v >> 15u; v *= 0x846ca68bu;
    v ^= v >> 16u;
    return float(v >> 8u) * (1.0 / 16777216.0);
}

float rpOlGrain(float x, float y, float pitch, uint seed) {
    x /= pitch; y /= pitch;
    int ix = int(floor(x));
    int iy = int(floor(y));
    float fx = saturate(x - float(ix));
    float fy = saturate(y - float(iy));
    float a = fx * fx * (3.0 - 2.0 * fx);
    float b = fy * fy * (3.0 - 2.0 * fy);
    return lerp(
        lerp(rpOlRand01(ix, iy, seed), rpOlRand01(ix + 1, iy, seed), a),
        lerp(rpOlRand01(ix, iy + 1, seed), rpOlRand01(ix + 1, iy + 1, seed), a),
        b
    );
}

float rpOlCoverage(float x, float y, float d, float distScale) {
    float baseW = olWidth;
    float w = (olDistScaleOn > 0.5) ? max(baseW * distScale, min(baseW, 0.70)) : baseW;
    float gap = olOffset * distScale;
    float opacity = olOpacity;
    float spacing = olSpacing * distScale;
    float wobble = olWobble * distScale;
    float loss = olBreaks;
    int nPasses = clamp(int(passes), 1, 5);
    uint baseSeed = seedEff;
    float alpha = 0.0;
    [unroll]
    for (int k = 0; k < 5; ++k) {
        if (k >= nPasses) break;
        uint key = baseSeed + uint(k) * 2917u;
        float u = 0.0, p = 1.0, fade = 1.0;
        if (wobble > 0.0 || loss > 0.0) {
            float longwave = rpOlGrain(x, y, 73.0, key + 5u) - 0.5;
            float middle = rpOlGrain(x, y, 19.0, key + 19u) - 0.5;
            float tooth = rpOlGrain(x, y, 4.8, key + 43u) - 0.5;
            float power = saturate(0.18 * wobble + 0.66 * loss);
            u = wobble * (k == 0 ? 0.54 : 1.0) * (2.05 * longwave + 0.97 * middle + 0.37 * tooth);
            p = 1.0 + power * (0.98 * (rpOlGrain(x, y, 29.0, key + 14u) - 0.5) + 0.65 * tooth);
            if (loss > 0.0) {
                float a = rpOlGrain(x, y, 43.0, key + 31u) * 0.76 + 0.24 * rpOlGrain(x, y, 12.0, key + 9u);
                float cut = loss * (k == 0 ? 0.37 : 0.88);
                float t = saturate((a - cut) / 0.18 + 0.5);
                fade = t * t * (3.0 - 2.0 * t);
            }
        }
        float centre = max(0.0, gap + w * 0.5 + float(k) * spacing + u);
        float pen = w * p * (k == 0 ? 1.0 : (0.79 - 0.065 * float(k))) * sqrt(fade);
        float delta = d - centre;
        float area = saturate(min(delta + 0.5, pen * 0.5) - max(delta - 0.5, -pen * 0.5));
        float amount = area * fade * opacity * (k == 0 ? 1.0 : (0.83 - 0.092 * float(k)));
        alpha += amount * (1.0 - alpha);
    }
    return alpha;
}

[numthreads(8, 8, 1)]
void main(uint3 id : SV_DispatchThreadID) {
    if (id.x >= width || id.y >= height) return;
    const uint idx = id.y * width + id.x;

    // Stage 4: Clear multi-set accumulator
    if (stage == 4u) {
        accumDst[idx] = float4(0.0, 0.0, 0.0, 0.0);
        return;
    }

    // Stage 0: Primary RayQuery -> exact per-pixel objectId + linear eye distance
    if (stage == 0u) {
        float2 uv = (float2(id.xy) + 0.5) / float2(width, height);
        float2 ndc = float2(uv.x * 2.0 - 1.0, 1.0 - uv.y * 2.0);
        RayDesc ray;
        float3 p0;
        if (orthoWidth > 0.0) {
            float4 nearP = mul(invVP, float4(ndc, -1.0, 1.0));
            float4 farP = mul(invVP, float4(ndc, 1.0, 1.0));
            p0 = nearP.xyz / nearP.w;
            float3 p1 = farP.xyz / farP.w;
            float3 seg = p1 - p0;
            float segLen = length(seg);
            ray.Origin = eye + p0;
            ray.Direction = (segLen > 1e-6) ? (seg / segLen) : camFwd;
            ray.TMin = 0.0;
            ray.TMax = max(segLen, farPlane * 2.0);
        } else {
            float4 nearP = mul(invVP, float4(ndc, -1.0, 1.0));
            p0 = nearP.xyz / nearP.w;
            ray.Origin = eye + p0;
            ray.Direction = normalize(p0);
            ray.TMin = 0.0;
            ray.TMax = farPlane * 2.0;
        }
        RayQuery<RAY_FLAG_FORCE_OPAQUE | RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> q;
        q.TraceRayInline(scene, RAY_FLAG_NONE, 1, ray);
        while (q.Proceed()) {}
        if (q.CommittedStatus() != COMMITTED_TRIANGLE_HIT) {
            hitDst[idx] = uint2(kMissObj, asuint(1e6f));
            return;
        }
        uint inst = q.CommittedInstanceID();
        uint tri = firstTri[inst] + q.CommittedPrimitiveIndex();
        uint obj = materials[tri] >> 16u;
        float3 relHit = p0 + ray.Direction * q.CommittedRayT();
        float linZ = max(dot(relHit, camFwd), 1e-4);
        hitDst[idx] = uint2(obj, asuint(linZ));
        return;
    }

    // Stage 1: Subpixel JFA Seed Init
    if (stage == 1u) {
        uint2 cur = hitSrc[idx];
        bool inside = isInSet(cur.x);
        if (inside) {
            jfaDst[idx] = float4(-1e6, -1e6, asfloat(cur.y), 0.0);
            return;
        }
        float2 bestSeed = float2(-1e5, -1e5);
        float bestZ = 1e6;
        float bestD = 2.0;
        static const int2 dirs[4] = { int2(1, 0), int2(-1, 0), int2(0, 1), int2(0, -1) };
        int2 p = int2(id.xy);
        [unroll]
        for (int j = 0; j < 4; ++j) {
            int2 nb = p + dirs[j];
            if (nb.x < 0 || nb.x >= int(width) || nb.y < 0 || nb.y >= int(height)) continue;
            uint2 qh = hitSrc[uint(nb.y) * width + uint(nb.x)];
            if (!isInSet(qh.x)) continue;
            float d = 0.5;
            if (d < bestD) {
                bestD = d;
                bestSeed = float2(p) + float2(dirs[j]) * d;
                bestZ = asfloat(qh.y);
            }
        }
        jfaDst[idx] = float4(bestSeed, bestZ, 0.0);
        return;
    }

    // Stage 2: Jump Flood Step (3x3 nearest-seed + linear silhouette depth propagation)
    if (stage == 2u) {
        float4 best = jfaSrc[idx];
        if (best.x < -5e5) {
            jfaDst[idx] = best;
            return;
        }
        int st = max(int(stepOrBit), 1);
        int2 p = int2(id.xy);
        float2 fp = float2(p);
        float bestDist2 = (best.x > -1e4) ? dot(fp - best.xy, fp - best.xy) : 1e20;
        [unroll]
        for (int dy = -1; dy <= 1; ++dy) {
            [unroll]
            for (int dx = -1; dx <= 1; ++dx) {
                if (dx == 0 && dy == 0) continue;
                int2 q = p + int2(dx * st, dy * st);
                if (q.x < 0 || q.x >= int(width) || q.y < 0 || q.y >= int(height)) continue;
                float4 cand = jfaSrc[uint(q.y) * width + uint(q.x)];
                if (cand.x <= -1e4) continue;
                float2 dd = fp - cand.xy;
                float d2 = dot(dd, dd);
                if (d2 < bestDist2) {
                    bestDist2 = d2;
                    best = cand;
                }
            }
        }
        jfaDst[idx] = best;
        return;
    }

    // Stage 3: Per-Set Hand-Drawn Ink Composite (linear-depth 3D occlusion + distance scale -> premultiplied Porter-Duff OVER)
    if (stage == 3u) {
        float4 jfa = jfaSrc[idx];
        if (jfa.x <= -1e4) return;
        float2 fp = float2(id.xy);
        float dist = length(fp - jfa.xy);
        if (dist >= olReach) return;
        float linSeed = jfa.z;
        if (depthOcclude != 0u) {
            uint2 curHit = hitSrc[idx];
            if (curHit.x != kMissObj) {
                float linScene = asfloat(curHit.y);
                float tol = max(linScene * 0.003, 0.002);
                if (linScene + tol < linSeed) return;
            }
        }
        float distScale = 1.0;
        if (olDistScaleOn > 0.5) {
            float effDist = (orthoWidth > 0.0) ? max(orthoWidth, 1e-4) : linSeed;
            if (effDist > 1e-4 && effDist < 5e5) {
                distScale = clamp(olRefDist / effDist, 0.06, 3.0);
            }
        }
        float olAlpha = rpOlCoverage(fp.x, fp.y, dist, distScale);
        if (olAlpha <= 1e-4) return;
        float4 acc = accumDst[idx];
        float invA = 1.0 - olAlpha;
        accumDst[idx] = float4(olColor * olAlpha + acc.rgb * invA, olAlpha + acc.a * invA);
    }
}
