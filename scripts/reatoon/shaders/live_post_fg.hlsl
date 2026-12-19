// ReaPencil Live Viewer — Pure Video-Player-Style GPU Post-Process Optical-Flow Frame Interpolation
// Runs 100% decoupled on the high-priority DX12 present queue across ALL GPUs (NVIDIA / AMD / Intel)
// with zero render-thread overhead and strict artifact suppression (sky streaks, car/mecha splotches).
//
// Stages:
//   0 = Build L0 half-res RGBA16F feature pyramid (Luma, Sobel Edge, Cb, Cr) from full-res RGBA8 frame
//   1 = Downsample RGBA16F feature pyramid (L0 -> L1 -> L2 -> L3 -> L4)
//   2 = Coarse-to-fine Optical Flow search + sub-pixel parabolic refinement (+ L4 scene-cut stats)
//   3 = Outlier-suppressing 3x3 median + edge-aware joint bilateral flow smoother
//   4 = Photometric-guarded bidirectional occlusion-aware midpoint warp (Full-res RGBA8)
//   5 = Clear scene-cut statistics buffer
//   6 = Clear half-res splatted midpoint flow buffer
//   7 = Confidence-prioritized + coherence-gated + photometric-gated forward midpoint splat

RWTexture2D<float4> outTex : register(u0);
RWStructuredBuffer<uint> auxBuf : register(u1);  // cutStats (stages 2,5) or midFlowBuf (stages 6,7)

Texture2D<float4> tex0 : register(t0);
Texture2D<float4> tex1 : register(t1);
Texture2D<float4> tex2 : register(t2);
Texture2D<float4> tex3 : register(t3);
StructuredBuffer<uint> cutStatsIn : register(t4);
StructuredBuffer<uint> midFlowIn : register(t5);

SamplerState linClamp : register(s0);

cbuffer PostFgParams : register(b0) {
    uint stage;
    uint dstW;
    uint dstH;
    uint srcW;
    uint srcH;
    uint flags;        // bit 0 = accumulateCutStats, bit 1 = hasCoarseFlow
    float alpha;       // interpolation time t in [0, 1]
    float cutThreshold;// global mean frame diff threshold for scene-cut snap
};

float3 rgbToYCbCr(float3 c) {
    float y  = dot(c, float3(0.2126, 0.7152, 0.0722));
    float cb = (c.b - y) * 0.5389;
    float cr = (c.r - y) * 0.6350;
    return float3(y, cb, cr);
}

float featureDist(float4 a, float4 b) {
    float dl = abs(a.x - b.x) * 1.35;
    float de = abs(a.y - b.y) * 1.60;
    float dc = (abs(a.z - b.z) + abs(a.w - b.w)) * 1.35;
    return dl + de + dc;
}

float patchCost3x3(int2 p, float2 disp, float2 invSize) {
    float2 dstCenter = float2(p) + 0.5 + disp;
    float cost = 0.0;
    [unroll]
    for (int oy = -1; oy <= 1; ++oy) {
        [unroll]
        for (int ox = -1; ox <= 1; ++ox) {
            float w = (ox == 0 && oy == 0) ? 2.0 : ((ox == 0 || oy == 0) ? 1.25 : 0.75);
            float2 uv0 = (float2(p + int2(ox, oy)) + 0.5) * invSize;
            float2 uv1 = (dstCenter + float2(ox, oy)) * invSize;
            float4 f0 = tex0.SampleLevel(linClamp, uv0, 0.0);
            float4 f1 = tex1.SampleLevel(linClamp, uv1, 0.0);
            float oob = (uv1.x < 0.0 || uv1.x > 1.0 || uv1.y < 0.0 || uv1.y > 1.0) ? 0.35 : 0.0;
            cost += w * (featureDist(f0, f1) + oob);
        }
    }
    return cost * (1.0 / 10.0);
}

float patchCost5x5(int2 p, float2 disp, float2 invSize) {
    float2 dstCenter = float2(p) + 0.5 + disp;
    float cost = 0.0;
    float wsum = 0.0;
    [unroll]
    for (int oy = -2; oy <= 2; ++oy) {
        [unroll]
        for (int ox = -2; ox <= 2; ++ox) {
            float w = 1.0 / (1.0 + 0.25 * float(ox * ox + oy * oy));
            float2 uv0 = (float2(p + int2(ox, oy)) + 0.5) * invSize;
            float2 uv1 = (dstCenter + float2(ox, oy)) * invSize;
            float4 f0 = tex0.SampleLevel(linClamp, uv0, 0.0);
            float4 f1 = tex1.SampleLevel(linClamp, uv1, 0.0);
            float oob = (uv1.x < 0.0 || uv1.x > 1.0 || uv1.y < 0.0 || uv1.y > 1.0) ? 0.35 : 0.0;
            cost += w * (featureDist(f0, f1) + oob);
            wsum += w;
        }
    }
    return cost / wsum;
}

float2 sampleFlowUv(Texture2D<float4> flowTex, float2 uv, float2 flowScaleToUv) {
    return flowTex.SampleLevel(linClamp, saturate(uv), 0.0).xy * flowScaleToUv;
}

// Confidence-prioritized packing: highest-confidence (lowest FB + photo + neighbor error) wins InterlockedMax!
// Never rewards runaway huge outlier vectors!
uint packMidFlow(float2 vL0, float conf01) {
    uint qx = uint(clamp(round(vL0.x * 8.0) + 1024.0, 0.0, 2047.0));
    uint qy = uint(clamp(round(vL0.y * 8.0) + 1024.0, 0.0, 2047.0));
    uint prio = uint(clamp(round(saturate(conf01) * 1022.0) + 1.0, 1.0, 1023.0));
    return (prio << 22u) | (qx << 11u) | qy;
}

bool unpackMidFlow(uint packed, out float2 vL0, out float conf01) {
    if (packed == 0u) {
        vL0 = float2(0.0, 0.0);
        conf01 = 0.0;
        return false;
    }
    conf01 = float(((packed >> 22u) & 1023u) - 1u) * (1.0 / 1022.0);
    float vx = (float((packed >> 11u) & 2047u) - 1024.0) * 0.125;
    float vy = (float(packed & 2047u) - 1024.0) * 0.125;
    vL0 = float2(vx, vy);
    return true;
}

float2 median9(float2 vals[9]) {
    float xs[9];
    float ys[9];
    [unroll] for (int k = 0; k < 9; ++k) { xs[k] = vals[k].x; ys[k] = vals[k].y; }
    [unroll]
    for (int i = 0; i < 5; ++i) {
        [unroll]
        for (int j = i + 1; j < 9; ++j) {
            if (xs[j] < xs[i]) { float t = xs[i]; xs[i] = xs[j]; xs[j] = t; }
            if (ys[j] < ys[i]) { float t = ys[i]; ys[i] = ys[j]; ys[j] = t; }
        }
    }
    return float2(xs[4], ys[4]);
}

[numthreads(8, 8, 1)]
void main(uint3 id : SV_DispatchThreadID) {
    // Stage 5: Clear scene-cut statistics buffer
    if (stage == 5u) {
        if (id.x == 0u && id.y == 0u) {
            auxBuf[0] = 0u;
            auxBuf[1] = 0u;
        }
        return;
    }

    if (id.x >= dstW || id.y >= dstH) return;

    // Stage 6: Clear half-res splatted midpoint flow buffer
    if (stage == 6u) {
        auxBuf[id.y * dstW + id.x] = 0u;
        return;
    }

    // Stage 7: Confidence-prioritized + coherence-gated + photometric-gated midpoint splat
    // tex0 = flowFwd (L0), tex1 = flowBwd (L0), tex2 = pyrA (L0), tex3 = pyrB (L0)
    if (stage == 7u) {
        int2 p = int2(id.xy);
        int2 maxP = int2(int(dstW) - 1, int(dstH) - 1);
        float2 invL0 = 1.0 / float2(max(dstW, 1u), max(dstH, 1u));
        float2 uvL0 = (float2(p) + 0.5) * invL0;
        float maxSplatMag = float(max(dstW, dstH)) * 0.14; // reject wild screen-spanning jumps

        float2 vF = tex0[p].xy;
        float magF = length(vF);
        if (magF > 0.25 && magF <= maxSplatMag) {
            // Local spatial coherence check: kills isolated vertical sky streaks & noisy edge spikes!
            float2 nAvgF = 0.25 * (
                tex0[clamp(p + int2(-1, 0), int2(0, 0), maxP)].xy +
                tex0[clamp(p + int2( 1, 0), int2(0, 0), maxP)].xy +
                tex0[clamp(p + int2( 0,-1), int2(0, 0), maxP)].xy +
                tex0[clamp(p + int2( 0, 1), int2(0, 0), maxP)].xy
            );
            float cohErrF = length(vF - nAvgF);
            float2 dstUvF = uvL0 + vF * invL0;
            if (cohErrF <= max(2.2, 0.28 * magF) &&
                dstUvF.x >= 0.0 && dstUvF.x <= 1.0 && dstUvF.y >= 0.0 && dstUvF.y <= 1.0) {
                float2 backAtDst = tex1.SampleLevel(linClamp, dstUvF, 0.0).xy;
                float fbErrF = length(vF + backAtDst);
                float photoErrF = featureDist(tex2[p], tex3.SampleLevel(linClamp, dstUvF, 0.0));
                float tolF = max(1.8, 0.16 * magF);
                if (fbErrF <= tolF && photoErrF <= 0.16) {
                    float conf = exp(-fbErrF * 0.55 - photoErrF * 7.5 - cohErrF * 0.30);
                    uint packedF = packMidFlow(vF, conf);
                    float2 pf = float2(p) + alpha * vF;
                    int2 b0 = int2(floor(pf));
                    [unroll]
                    for (int oy = 0; oy <= 1; ++oy) {
                        [unroll]
                        for (int ox = 0; ox <= 1; ++ox) {
                            int2 q = b0 + int2(ox, oy);
                            if (q.x >= 0 && q.x < int(dstW) && q.y >= 0 && q.y < int(dstH)) {
                                InterlockedMax(auxBuf[uint(q.y) * dstW + uint(q.x)], packedF);
                            }
                        }
                    }
                }
            }
        }

        float2 vB = tex1[p].xy;
        float magB = length(vB);
        if (magB > 0.25 && magB <= maxSplatMag) {
            float2 nAvgB = 0.25 * (
                tex1[clamp(p + int2(-1, 0), int2(0, 0), maxP)].xy +
                tex1[clamp(p + int2( 1, 0), int2(0, 0), maxP)].xy +
                tex1[clamp(p + int2( 0,-1), int2(0, 0), maxP)].xy +
                tex1[clamp(p + int2( 0, 1), int2(0, 0), maxP)].xy
            );
            float cohErrB = length(vB - nAvgB);
            float2 dstUvB = uvL0 + vB * invL0;
            if (cohErrB <= max(2.2, 0.28 * magB) &&
                dstUvB.x >= 0.0 && dstUvB.x <= 1.0 && dstUvB.y >= 0.0 && dstUvB.y <= 1.0) {
                float2 fwdAtDst = tex0.SampleLevel(linClamp, dstUvB, 0.0).xy;
                float fbErrB = length(vB + fwdAtDst);
                float photoErrB = featureDist(tex3[p], tex2.SampleLevel(linClamp, dstUvB, 0.0));
                float tolB = max(1.8, 0.16 * magB);
                if (fbErrB <= tolB && photoErrB <= 0.16) {
                    float conf = exp(-fbErrB * 0.55 - photoErrB * 7.5 - cohErrB * 0.30);
                    uint packedB = packMidFlow(-vB, conf);
                    float2 pb = float2(p) + (1.0 - alpha) * vB;
                    int2 b0 = int2(floor(pb));
                    [unroll]
                    for (int oy = 0; oy <= 1; ++oy) {
                        [unroll]
                        for (int ox = 0; ox <= 1; ++ox) {
                            int2 q = b0 + int2(ox, oy);
                            if (q.x >= 0 && q.x < int(dstW) && q.y >= 0 && q.y < int(dstH)) {
                                InterlockedMax(auxBuf[uint(q.y) * dstW + uint(q.x)], packedB);
                            }
                        }
                    }
                }
            }
        }
        return;
    }

    float2 invDst = 1.0 / float2(max(dstW, 1u), max(dstH, 1u));
    float2 uv = (float2(id.xy) + 0.5) * invDst;

    // Stage 0: Full-res RGBA8 -> Half-res RGBA16F (Luma, Sobel Edge, Cb, Cr)
    if (stage == 0u) {
        float2 invSrc = 1.0 / float2(max(srcW, 1u), max(srcH, 1u));
        float3 c00 = tex0.SampleLevel(linClamp, uv + float2(-0.5, -0.5) * invSrc, 0.0).rgb;
        float3 c10 = tex0.SampleLevel(linClamp, uv + float2( 0.5, -0.5) * invSrc, 0.0).rgb;
        float3 c01 = tex0.SampleLevel(linClamp, uv + float2(-0.5,  0.5) * invSrc, 0.0).rgb;
        float3 c11 = tex0.SampleLevel(linClamp, uv + float2( 0.5,  0.5) * invSrc, 0.0).rgb;
        float3 avg = 0.25 * (c00 + c10 + c01 + c11);
        float3 ycc = rgbToYCbCr(avg);

        float3 cL = tex0.SampleLevel(linClamp, uv + float2(-1.5,  0.0) * invSrc, 0.0).rgb;
        float3 cR = tex0.SampleLevel(linClamp, uv + float2( 1.5,  0.0) * invSrc, 0.0).rgb;
        float3 cT = tex0.SampleLevel(linClamp, uv + float2( 0.0, -1.5) * invSrc, 0.0).rgb;
        float3 cB = tex0.SampleLevel(linClamp, uv + float2( 0.0,  1.5) * invSrc, 0.0).rgb;
        float gx = length(cR - cL);
        float gy = length(cB - cT);
        float edge = saturate(sqrt(gx * gx + gy * gy) * 1.4);

        outTex[id.xy] = float4(ycc.x, edge, ycc.y, ycc.z);
        return;
    }

    // Stage 1: Downsample RGBA16F feature pyramid
    if (stage == 1u) {
        float2 invSrc = 1.0 / float2(max(srcW, 1u), max(srcH, 1u));
        float4 s00 = tex0.SampleLevel(linClamp, uv + float2(-0.5, -0.5) * invSrc, 0.0);
        float4 s10 = tex0.SampleLevel(linClamp, uv + float2( 0.5, -0.5) * invSrc, 0.0);
        float4 s01 = tex0.SampleLevel(linClamp, uv + float2(-0.5,  0.5) * invSrc, 0.0);
        float4 s11 = tex0.SampleLevel(linClamp, uv + float2( 0.5,  0.5) * invSrc, 0.0);
        float4 avg = 0.25 * (s00 + s10 + s01 + s11);
        float maxEdge = max(max(s00.y, s10.y), max(s01.y, s11.y));
        avg.y = lerp(avg.y, maxEdge, 0.35);
        outTex[id.xy] = avg;
        return;
    }

    // Stage 2: Smoothness-prioritized coarse-to-fine Optical Flow search
    if (stage == 2u) {
        int2 p = int2(id.xy);
        if ((flags & 1u) != 0u) {
            float4 fA = tex0.SampleLevel(linClamp, uv, 0.0);
            float4 fB = tex1.SampleLevel(linClamp, uv, 0.0);
            float d = abs(fA.x - fB.x) + 0.65 * (abs(fA.z - fB.z) + abs(fA.w - fB.w));
            uint q = uint(saturate(d) * 256.0 + 0.5);
            InterlockedAdd(auxBuf[0], q);
            InterlockedAdd(auxBuf[1], 1u);
        }

        bool hasCoarse = ((flags & 2u) != 0u);
        float2 pred = float2(0.0, 0.0);
        float bestPredCost = 1e9;

        if (hasCoarse) {
            float2 invCoarse = 1.0 / float2(max(srcW, 1u), max(srcH, 1u));
            float2 scaleToFine = float2(float(dstW) / float(max(srcW, 1u)),
                                        float(dstH) / float(max(srcH, 1u)));
            const float2 offsets[5] = {
                float2(0.0, 0.0), float2(-1.0, 0.0), float2(1.0, 0.0), float2(0.0, -1.0), float2(0.0, 1.0)
            };
            [unroll]
            for (int k = 0; k < 5; ++k) {
                float2 cand = tex2.SampleLevel(linClamp, saturate(uv + offsets[k] * invCoarse), 0.0).xy * scaleToFine;
                float c = patchCost3x3(p, cand, invDst) + (k == 0 ? 0.0 : 0.004);
                if (c < bestPredCost) {
                    bestPredCost = c;
                    pred = cand;
                }
            }
            float zeroCost = patchCost3x3(p, float2(0.0, 0.0), invDst);
            if (zeroCost + 0.025 < bestPredCost) {
                bestPredCost = zeroCost;
                pred = float2(0.0, 0.0);
            }
        } else {
            bestPredCost = patchCost5x5(p, float2(0.0, 0.0), invDst);
        }

        float2 bestDisp = pred;
        float bestCost = bestPredCost;
        float2 basePred = floor(pred + 0.5);
        int radius = hasCoarse ? 2 : 3;

        for (int dy = -radius; dy <= radius; ++dy) {
            for (int dx = -radius; dx <= radius; ++dx) {
                float2 d = basePred + float2(dx, dy);
                float c = hasCoarse
                    ? (patchCost3x3(p, d, invDst) + 0.016 * length(d - pred))
                    : (patchCost5x5(p, d, invDst) + 0.012 * length(d));
                if (c < bestCost) {
                    bestCost = c;
                    bestDisp = d;
                }
            }
        }

        float cC = hasCoarse ? patchCost3x3(p, bestDisp, invDst) : patchCost5x5(p, bestDisp, invDst);
        float cL = hasCoarse ? patchCost3x3(p, bestDisp + float2(-1.0, 0.0), invDst) : patchCost5x5(p, bestDisp + float2(-1.0, 0.0), invDst);
        float cR = hasCoarse ? patchCost3x3(p, bestDisp + float2( 1.0, 0.0), invDst) : patchCost5x5(p, bestDisp + float2( 1.0, 0.0), invDst);
        float cT = hasCoarse ? patchCost3x3(p, bestDisp + float2( 0.0,-1.0), invDst) : patchCost5x5(p, bestDisp + float2( 0.0,-1.0), invDst);
        float cB = hasCoarse ? patchCost3x3(p, bestDisp + float2( 0.0, 1.0), invDst) : patchCost5x5(p, bestDisp + float2( 0.0, 1.0), invDst);

        float denomX = cL + cR - 2.0 * cC;
        float denomY = cT + cB - 2.0 * cC;
        float subX = (denomX > 1e-4) ? clamp(0.5 * (cL - cR) / denomX, -0.5, 0.5) : 0.0;
        float subY = (denomY > 1e-4) ? clamp(0.5 * (cT - cB) / denomY, -0.5, 0.5) : 0.0;

        float2 finalFlow = bestDisp + float2(subX, subY);
        float maxMag = float(max(dstW, dstH)) * 0.14;
        float mag = length(finalFlow);
        if (mag > maxMag && mag > 1e-5) finalFlow *= (maxMag / mag);

        outTex[id.xy] = float4(finalFlow, 0.0, 0.0);
        return;
    }

    // Stage 3: Strong outlier-killing 3x3 median + edge-aware joint bilateral flow smoother
    if (stage == 3u) {
        float4 centerFeat = tex1.SampleLevel(linClamp, uv, 0.0);
        float2 vals[9];
        float2 sumFlow = float2(0.0, 0.0);
        float sumW = 0.0;
        int idx = 0;

        [unroll]
        for (int oy = -1; oy <= 1; ++oy) {
            [unroll]
            for (int ox = -1; ox <= 1; ++ox) {
                float2 nuv = saturate(uv + float2(ox, oy) * invDst);
                float2 nf = tex0.SampleLevel(linClamp, nuv, 0.0).xy;
                float4 nfeat = tex1.SampleLevel(linClamp, nuv, 0.0);
                vals[idx++] = nf;

                float spatialW = (ox == 0 && oy == 0) ? 1.5 : ((ox == 0 || oy == 0) ? 1.0 : 0.7);
                float featD = featureDist(centerFeat, nfeat);
                float w = spatialW * exp(-featD * 9.0);
                sumFlow += nf * w;
                sumW += w;
            }
        }

        float2 bilat = sumFlow / max(sumW, 1e-5);
        float2 med = median9(vals);
        float spike = length(bilat - med);
        // Any isolated runaway spike (>1.5 texels off its 3x3 median) snaps straight to the clean median!
        float medBlend = saturate(0.40 + spike * 0.45);
        outTex[id.xy] = float4(lerp(bilat, med, medBlend), 0.0, 0.0);
        return;
    }

    // Stage 4: Photometric-guarded bidirectional occlusion-aware midpoint warp (Full-res RGBA8)
    if (stage == 4u) {
        uint statCnt = max(cutStatsIn[1], 1u);
        float meanDiff = float(cutStatsIn[0]) / (256.0 * float(statCnt));
        if (meanDiff > cutThreshold) {
            float4 snap = (alpha < 0.5) ? tex0[id.xy] : tex1[id.xy];
            outTex[id.xy] = float4(saturate(snap.rgb), 1.0);
            return;
        }

        float2 flowToUv = 1.0 / float2(max(srcW, 1u), max(srcH, 1u));
        float2 uvToPx = float2(dstW, dstH);

        float3 rawA = tex0[id.xy].rgb;
        float3 rawB = tex1[id.xy].rgb;
        float rawDiff = length(rawA - rawB);
        float3 cleanBlend = lerp(rawA, rawB, alpha);

        // Read splatted midpoint flow at half-res (srcW x srcH) weighted by bilinear footprint * confidence
        float2 l0Coord = uv * float2(srcW, srcH) - 0.5;
        int2 l0Base = int2(floor(l0Coord));
        float2 l0Frac = frac(l0Coord);

        float2 splatSum = float2(0.0, 0.0);
        float splatW = 0.0;
        float confSum = 0.0;
        [unroll]
        for (int oy = 0; oy <= 1; ++oy) {
            [unroll]
            for (int ox = 0; ox <= 1; ++ox) {
                int2 q = clamp(l0Base + int2(ox, oy), int2(0, 0), int2(int(srcW) - 1, int(srcH) - 1));
                uint pk = midFlowIn[uint(q.y) * srcW + uint(q.x)];
                float2 vf;
                float cf;
                if (unpackMidFlow(pk, vf, cf)) {
                    float bw = (ox == 0 ? (1.0 - l0Frac.x) : l0Frac.x) * (oy == 0 ? (1.0 - l0Frac.y) : l0Frac.y);
                    float w = bw * (0.1 + cf);
                    splatSum += vf * w;
                    splatW += w;
                    confSum += cf * bw;
                }
            }
        }

        bool hasSplat = (splatW > 0.04);
        float2 vMidUv = hasSplat ? ((splatSum / splatW) * flowToUv) : float2(0.0, 0.0);
        float splatConf = hasSplat ? saturate(confSum) : 0.0;

        // Fill isolated 1-texel interior cracks without dilating silhouettes
        if (!hasSplat && rawDiff >= 0.025) {
            float2 ringSum = float2(0.0, 0.0);
            float ringConf = 0.0;
            int ringCnt = 0;
            int2 l0Center = clamp(int2(floor(uv * float2(srcW, srcH))), int2(0, 0), int2(int(srcW) - 1, int(srcH) - 1));
            [unroll]
            for (int oy = -1; oy <= 1; ++oy) {
                [unroll]
                for (int ox = -1; ox <= 1; ++ox) {
                    if (ox == 0 && oy == 0) continue;
                    int2 q = clamp(l0Center + int2(ox, oy), int2(0, 0), int2(int(srcW) - 1, int(srcH) - 1));
                    uint pk = midFlowIn[uint(q.y) * srcW + uint(q.x)];
                    float2 vf;
                    float cf;
                    if (unpackMidFlow(pk, vf, cf)) {
                        ringSum += vf;
                        ringConf += cf;
                        ringCnt += 1;
                    }
                }
            }
            if (ringCnt >= 5) {
                hasSplat = true;
                vMidUv = (ringSum / float(ringCnt)) * flowToUv;
                splatConf = ringConf / float(ringCnt);
            }
        }

        if (!hasSplat) {
            if (rawDiff < 0.03) {
                outTex[id.xy] = float4(saturate(cleanBlend), 1.0);
                return;
            }
            float2 vF0 = sampleFlowUv(tex2, uv, flowToUv);
            float2 vB0 = sampleFlowUv(tex3, uv, flowToUv);
            float magF = length(vF0 * uvToPx);
            float magB = length(vB0 * uvToPx);
            float fbF = length((vF0 + sampleFlowUv(tex3, uv + vF0, flowToUv)) * uvToPx);
            float fbB = length((vB0 + sampleFlowUv(tex2, uv + vB0, flowToUv)) * uvToPx);
            bool aMovedAway = (magF > 2.5) && (fbF <= max(3.0, 0.18 * magF));
            bool bMovedIn   = (magB > 2.5) && (fbB <= max(3.0, 0.18 * magB));
            if (aMovedAway && !bMovedIn) {
                outTex[id.xy] = float4(saturate(rawB), 1.0);
                return;
            }
            if (bMovedIn && !aMovedAway) {
                outTex[id.xy] = float4(saturate(rawA), 1.0);
                return;
            }
            outTex[id.xy] = float4(saturate(cleanBlend), 1.0);
            return;
        }

        float2 pA = uv - alpha * vMidUv;
        float2 pB = uv + (1.0 - alpha) * vMidUv;
        float3 colA = tex0.SampleLevel(linClamp, saturate(pA), 0.0).rgb;
        float3 colB = tex1.SampleLevel(linClamp, saturate(pB), 0.0).rgb;

        // IRONCLAD PHOTOMETRIC SAFETY GUARD:
        // 1. Flat sky / static low-diff areas: never let a stray warp corrupt a clean sky pixel!
        // 2. Complex overlapping action (cars/bus/robots/sword): if warped A & B disagree sharply in color
        //    and warp made error worse than unwarped, smoothly fall back to clean temporal blend (zero splotches/tearing!).
        float warpDiff = length(colA - colB);
        if (rawDiff < 0.035 && warpDiff > rawDiff + 0.025) {
            outTex[id.xy] = float4(saturate(cleanBlend), 1.0);
            return;
        }

        float2 fAtA = sampleFlowUv(tex2, pA, flowToUv);
        float2 bAtB = sampleFlowUv(tex3, pB, flowToUv);
        float confA = exp(-length((fAtA - vMidUv) * uvToPx) * 0.40);
        float confB = exp(-length((-bAtB - vMidUv) * uvToPx) * 0.40);
        bool oobA = (pA.x < 0.0 || pA.x > 1.0 || pA.y < 0.0 || pA.y > 1.0);
        bool oobB = (pB.x < 0.0 || pB.x > 1.0 || pB.y < 0.0 || pB.y > 1.0);
        float wA = oobA ? 0.0 : (1.0 - alpha) * (0.04 + 0.96 * confA);
        float wB = oobB ? 0.0 : alpha * (0.04 + 0.96 * confB);

        float3 warped = (wA + wB < 1e-4) ? cleanBlend : ((colA * wA + colB * wB) / (wA + wB));

        // Soft photometric fallback when warped colors diverge sharply (prevents teleported chunks on cars/mecha!)
        float mismatch = max(0.0, warpDiff - 0.14);
        float fallbackAmt = saturate(mismatch * 5.0);
        if (warpDiff > rawDiff * 0.90 + 0.05) {
            fallbackAmt = max(fallbackAmt, saturate((warpDiff - rawDiff) * 4.0));
        }
        // Also attenuate low-confidence splats smoothly
        fallbackAmt = saturate(max(fallbackAmt, (1.0 - splatConf) * 0.35));

        float3 result = lerp(warped, cleanBlend, fallbackAmt);
        outTex[id.xy] = float4(saturate(result), 1.0);
        return;
    }
}
