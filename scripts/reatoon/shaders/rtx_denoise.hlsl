// ReaPencil Dual-Channel Multi-Pass A-Trous Denoiser & Volumetric Temporal Reprojection (CS 6.5)
//   Mode 4 (passIndex & 0x380 == 0x380): Motion-Vector-Guided Temporal Reprojection + Variance Clamp for Volumetric Fog
//   Mode 3 (passIndex & 0x300 == 0x300): Depth-Aware Spatial A-Trous for Volumetric Fog
//   Mode 2 (passIndex & 0x200 == 0x200): Lightweight 3x3 Firefly Despeckle + Combine for OIDN
//   Mode 1 (passIndex & 0x100 == 0x100): Multi-pass firefly-clamped Specular A-Trous (rough < 0.04 mirrors untouched!)
//   Mode 0 (passIndex < 0x100):          Multi-pass demodulated Diffuse A-Trous + final combine with denoised gSpecTex

cbuffer DenoiseCB : register(b0) {
    uint gWidth;
    uint gHeight;
    uint gStepSize;
    uint gSampleCount;   // 0 = denoise OFF (raw diff + spec combine)
    uint gPassIndex;     // low 8 bits = pass idx, bit 8 (0x100)=spec, 0x200=OIDN pre, 0x300=vol spatial, 0x380=vol temporal
    uint gTotalPasses;
    float gPhiColor;
    float gPhiNormal;
    float gTemporalAlpha;
    uint gTemporalFlags; // bit0 = enable motion-vector temporal reprojection from gAlbedo (volHistory)
    uint gPad0;
    uint gPad1;
};

Texture2D<float4> gInput : register(t0);
Texture2D<float4> gAlbedo : register(t1);        // rgb = firstAlbedo, a = firstRoughness (or volHistoryTex in Mode 0x380)
Texture2D<float4> gNormalDepth : register(t2);   // xyz = shadN, w = linearDepth
Texture2D<float4> gSpecTex : register(t3);       // denoised specular (or motionVecTex in Mode 0x380)
Texture2D<float4> gPrevNormDepth : register(t4); // previous-frame linear depth for Mode 0x380 disocclusion checks
RWTexture2D<float4> gOutput : register(u0);

static const float kKernel[3] = { 1.0f, 2.0f / 3.0f, 1.0f / 6.0f };

float lum(float3 c) {
    return dot(c, float3(0.2126f, 0.7152f, 0.0722f));
}

[numthreads(8, 8, 1)]
void main(uint3 tid : SV_DispatchThreadID) {
    if (tid.x >= gWidth || tid.y >= gHeight) return;

    int2 p = int2(tid.xy);
    int2 maxCoord = int2(int(gWidth) - 1, int(gHeight) - 1);
    float4 centerIn = gInput.Load(int3(p, 0));
    float4 centerAlb = gAlbedo.Load(int3(p, 0));
    float4 centerND = gNormalDepth.Load(int3(p, 0));

    // =========================================================================
    // MODE 4 (0x380): Motion-Vector-Guided Temporal Reprojection for Volumetric Fog
    //   t0 = current accumVolTex, t1 = prev volHistoryTex, t2 = cur normDepthTex,
    //   t3 = cur motionVecTex (prevPixel - curPixel), t4 = prevNormDepthTex.
    //   Uses depth-validated 2x2 bilinear reprojection + 3x3 depth-aware variance
    //   clamping for zero ghosting while eliminating low-spp fog sparkles!
    // =========================================================================
    if ((gPassIndex & 0x380u) == 0x380u) {
        float3 curVol = max(centerIn.rgb, float3(0.0f, 0.0f, 0.0f));
        float curTr = saturate(centerIn.a);
        if (gSampleCount == 0u) {
            gOutput[tid.xy] = float4(curVol, curTr);
            return;
        }
        float cD = centerND.w;
        bool curIsSky = (cD >= 5e5f);
        float phiD = max(0.06f * min(cD, 1e4f), 0.25f);

        // Depth-aware 3x3 neighborhood moments of current volumetric fog
        float3 m1 = float3(0.0f, 0.0f, 0.0f);
        float3 m2 = float3(0.0f, 0.0f, 0.0f);
        float mW = 0.0f;
        [unroll]
        for (int j = -1; j <= 1; ++j) {
            [unroll]
            for (int i = -1; i <= 1; ++i) {
                int2 q = clamp(p + int2(i, j), int2(0, 0), maxCoord);
                float qD = gNormalDepth.Load(int3(q, 0)).w;
                float wGeo = (curIsSky && qD >= 5e5f) ? 1.0f : exp(-abs(cD - qD) / phiD);
                if (wGeo < 0.20f && (i != 0 || j != 0)) continue;
                float3 qV = max(gInput.Load(int3(q, 0)).rgb, float3(0.0f, 0.0f, 0.0f));
                m1 += qV * wGeo;
                m2 += qV * qV * wGeo;
                mW += wGeo;
            }
        }
        float3 localMean = (mW > 1e-4f) ? (m1 / mW) : curVol;
        float3 localStd = (mW > 1e-4f)
            ? sqrt(max(m2 / mW - localMean * localMean, float3(0.0f, 0.0f, 0.0f)))
            : float3(0.0f, 0.0f, 0.0f);

        // Despike extreme single-pixel volumetric fireflies on low-spp interactive frames
        if (gSampleCount <= 16u && mW > 1e-4f) {
            curVol = min(curVol, localMean + localStd * 1.75f + localMean * 0.25f + float3(0.015f, 0.015f, 0.015f));
        }

        // Motion-vector-guided temporal reprojection with depth disocclusion & variance clamping
        if ((gTemporalFlags & 1u) != 0u) {
            float2 mv = gSpecTex.Load(int3(p, 0)).xy;
            float2 prevPos = float2(p) + float2(0.5f, 0.5f) + mv;
            if (all(prevPos >= float2(0.5f, 0.5f)) && all(prevPos <= float2(float(gWidth) - 0.5f, float(gHeight) - 0.5f))) {
                float2 baseF = prevPos - float2(0.5f, 0.5f);
                int2 b0 = int2(floor(baseF));
                float2 f = saturate(baseF - float2(b0));
                float3 hSum = float3(0.0f, 0.0f, 0.0f);
                float hW = 0.0f;
                [unroll]
                for (int oy = 0; oy <= 1; ++oy) {
                    [unroll]
                    for (int ox = 0; ox <= 1; ++ox) {
                        int2 tp = clamp(b0 + int2(ox, oy), int2(0, 0), maxCoord);
                        float prevD = gPrevNormDepth.Load(int3(tp, 0)).w;
                        bool prevIsSky = (prevD >= 5e5f);
                        if (prevIsSky != curIsSky) continue;
                        float relD = curIsSky ? 0.0f : (abs(prevD - cD) / max(min(cD, prevD), 1.0f));
                        if (!curIsSky && relD >= 0.22f) continue;
                        float bw = ((ox == 0) ? (1.0f - f.x) : f.x) * ((oy == 0) ? (1.0f - f.y) : f.y);
                        float dw = curIsSky ? 1.0f : exp(-relD * 6.0f);
                        float w = bw * dw;
                        hSum += max(gAlbedo.Load(int3(tp, 0)).rgb, float3(0.0f, 0.0f, 0.0f)) * w;
                        hW += w;
                    }
                }
                if (hW > 1e-4f) {
                    float3 histCol = hSum / hW;
                    float3 boxMin = max(localMean - localStd * 1.8f - float3(0.01f, 0.01f, 0.01f), float3(0.0f, 0.0f, 0.0f));
                    float3 boxMax = localMean + localStd * 1.8f + localMean * 0.25f + float3(0.02f, 0.02f, 0.02f);
                    float3 clampedHist = clamp(histCol, boxMin, boxMax);
                    float effAlpha = lerp(0.55f, saturate(gTemporalAlpha), saturate(hW * 2.0f));
                    curVol = lerp(clampedHist, curVol, effAlpha);
                }
            }
        }
        gOutput[tid.xy] = float4(max(curVol, float3(0.0f, 0.0f, 0.0f)), curTr);
        return;
    }

    // =========================================================================
    // MODE 3 (0x300): Depth-Aware Atmospheric Volumetric Fog A-Trous Denoiser
    //   Runs over ALL pixels (Arnold + Toon + Background), using ONLY linear
    //   depth silhouettes (ignores surface normals/albedo) and preserving exact
    //   Beer-Lambert transmittance in .a!
    // =========================================================================
    if ((gPassIndex & 0x300u) == 0x300u) {
        uint vPassIdx = gPassIndex & 0xFFu;
        if (gSampleCount == 0u || vPassIdx == 0xFFu) {
            gOutput[tid.xy] = float4(max(centerIn.rgb, float3(0.0f, 0.0f, 0.0f)), saturate(centerIn.a));
            return;
        }
        float cD = centerND.w;
        float phiD = max(0.06f * min(cD, 1e4f), 0.25f);
        float3 cVal = max(centerIn.rgb, float3(0.0f, 0.0f, 0.0f));

        // Pass 0 mild 3x3 depth-aware firefly suppression for low-spp interactive frames
        if (vPassIdx == 0u && gSampleCount <= 16u) {
            float3 m1 = float3(0.0f, 0.0f, 0.0f);
            float3 m2 = float3(0.0f, 0.0f, 0.0f);
            float mW = 0.0f;
            [unroll]
            for (int j = -1; j <= 1; ++j) {
                [unroll]
                for (int i = -1; i <= 1; ++i) {
                    int2 q = clamp(p + int2(i, j), int2(0, 0), maxCoord);
                    float qD = gNormalDepth.Load(int3(q, 0)).w;
                    float wGeo = exp(-abs(cD - qD) / phiD);
                    if (wGeo < 0.20f && (i != 0 || j != 0)) continue;
                    float3 qV = max(gInput.Load(int3(q, 0)).rgb, float3(0.0f, 0.0f, 0.0f));
                    m1 += qV * wGeo;
                    m2 += qV * qV * wGeo;
                    mW += wGeo;
                }
            }
            if (mW > 1e-4f) {
                float3 localMean = m1 / mW;
                float3 localStd = sqrt(max(m2 / mW - localMean * localMean, float3(0.0f, 0.0f, 0.0f)));
                cVal = min(cVal, localMean + localStd * 2.0f + localMean * 0.35f + float3(0.02f, 0.02f, 0.02f));
            }
        }

        float cLum = lum(cVal);
        float sppScale = (gSampleCount <= 8u) ? 2.4f : ((gSampleCount <= 32u) ? 1.4f : 0.75f);
        float phiVol = max(sppScale * (0.45f * cLum + 0.08f), 0.03f);

        float3 sumC = cVal;
        float sumW = 1.0f;
        int step = int(gStepSize);
        [unroll]
        for (int dy = -2; dy <= 2; ++dy) {
            [unroll]
            for (int dx = -2; dx <= 2; ++dx) {
                if (dx == 0 && dy == 0) continue;
                int2 q = clamp(p + int2(dx, dy) * step, int2(0, 0), maxCoord);
                float qD = gNormalDepth.Load(int3(q, 0)).w;
                float3 qV = max(gInput.Load(int3(q, 0)).rgb, float3(0.0f, 0.0f, 0.0f));
                float wD = exp(-abs(cD - qD) / phiD);
                float wL = exp(-abs(cLum - lum(qV)) / phiVol);
                float w = kKernel[abs(dx)] * kKernel[abs(dy)] * wD * wL;
                sumC += qV * w;
                sumW += w;
            }
        }
        gOutput[tid.xy] = float4(max(sumC / max(sumW, 1e-6f), float3(0.0f, 0.0f, 0.0f)), saturate(centerIn.a));
        return;
    }

    if (centerIn.a < 0.5f) {
        gOutput[tid.xy] = centerIn;
        return;
    }

    bool isSpecMode = ((gPassIndex & 0x100u) != 0u);
    bool isOidnPreFilter = ((gPassIndex & 0x200u) != 0u);
    uint passIdx = gPassIndex & 0xFFu;

    // Denoise OFF: combine raw diffuse + raw specular directly
    if (gSampleCount == 0u && !isOidnPreFilter) {
        float3 rawSpec = gSpecTex.Load(int3(p, 0)).rgb;
        gOutput[tid.xy] = float4(max(centerIn.rgb + rawSpec, float3(0, 0, 0)), centerIn.a);
        return;
    }

    float cRough = saturate(centerAlb.a);
    float3 cN = centerND.xyz;
    float cD = centerND.w;
    float phiD = max(0.035f * cD, 0.04f);

    // =========================================================================
    // MODE 2 (0x200): Lightweight 3x3 Firefly Despeckle + Combine for Intel OIDN
    //   Removes extreme single-pixel indirect/glossy firefly outliers that otherwise
    //   cause U-Net blotches on dark recessed ceilings, while keeping normal pixels
    //   and sharp mirror reflections (rough < 0.04) 100% intact!
    // =========================================================================
    if (isOidnPreFilter) {
        float3 cDiff = centerIn.rgb;
        float3 cSpec = gSpecTex.Load(int3(p, 0)).rgb;
        if (cRough < 0.04f) {
            gOutput[tid.xy] = float4(max(cDiff + cSpec, float3(0, 0, 0)), centerIn.a);
            return;
        }
        float3 dM1 = float3(0, 0, 0), dM2 = float3(0, 0, 0);
        float3 sM1 = float3(0, 0, 0), sM2 = float3(0, 0, 0);
        float mW = 0.0f;
        [unroll]
        for (int j = -1; j <= 1; ++j) {
            [unroll]
            for (int i = -1; i <= 1; ++i) {
                int2 q = clamp(p + int2(i, j), int2(0, 0), maxCoord);
                float4 qD = gInput.Load(int3(q, 0));
                if (qD.a < 0.5f) continue;
                float4 qND = gNormalDepth.Load(int3(q, 0));
                float wGeo = pow(max(dot(cN, qND.xyz), 0.0f), 32.0f) * exp(-abs(cD - qND.w) / phiD);
                if (wGeo < 0.20f && (i != 0 || j != 0)) continue;
                float3 qS = gSpecTex.Load(int3(q, 0)).rgb;
                dM1 += qD.rgb * wGeo;
                dM2 += qD.rgb * qD.rgb * wGeo;
                sM1 += qS * wGeo;
                sM2 += qS * qS * wGeo;
                mW += wGeo;
            }
        }
        if (mW > 1e-4f) {
            float3 dMean = dM1 / mW;
            float3 dStd = sqrt(max(dM2 / mW - dMean * dMean, float3(0, 0, 0)));
            cDiff = min(cDiff, dMean + dStd * 1.5f + dMean * 0.25f + float3(0.04f, 0.04f, 0.04f));

            float3 sMean = sM1 / mW;
            float3 sStd = sqrt(max(sM2 / mW - sMean * sMean, float3(0, 0, 0)));
            cSpec = min(cSpec, sMean + sStd * 1.25f + sMean * 0.20f + float3(0.03f, 0.03f, 0.03f));
        }
        gOutput[tid.xy] = float4(max(cDiff + cSpec, float3(0, 0, 0)), centerIn.a);
        return;
    }

    // =========================================================================
    // MODE 1: Multi-Pass Firefly-Clamped Specular A-Trous
    // =========================================================================
    if (isSpecMode) {
        // Pure mirrors (rough < 0.04, e.g. varnished table wood rim): 100% untouched razor-sharp!
        if (cRough < 0.04f) {
            gOutput[tid.xy] = centerIn;
            return;
        }

        float3 centerVal = centerIn.rgb;

        // Pass 0 specular firefly suppression: eliminates bright single-pixel white dots on glossy ceilings/columns/bulbs
        if (passIdx == 0u) {
            float3 m1 = float3(0, 0, 0);
            float3 m2 = float3(0, 0, 0);
            float mW = 0.0f;
            [unroll]
            for (int j = -1; j <= 1; ++j) {
                [unroll]
                for (int i = -1; i <= 1; ++i) {
                    int2 q = clamp(p + int2(i, j), int2(0, 0), maxCoord);
                    float4 qIn = gInput.Load(int3(q, 0));
                    if (qIn.a < 0.5f) continue;
                    float4 qND = gNormalDepth.Load(int3(q, 0));
                    float4 qAlb = gAlbedo.Load(int3(q, 0));
                    float wGeo = pow(max(dot(cN, qND.xyz), 0.0f), 32.0f)
                               * exp(-abs(cD - qND.w) / phiD)
                               * exp(-abs(cRough - saturate(qAlb.a)) * 12.0f);
                    if (wGeo < 0.15f && (i != 0 || j != 0)) continue;
                    m1 += qIn.rgb * wGeo;
                    m2 += qIn.rgb * qIn.rgb * wGeo;
                    mW += wGeo;
                }
            }
            if (mW > 1e-4f) {
                float3 localMean = m1 / mW;
                float3 localStd = sqrt(max(m2 / mW - localMean * localMean, float3(0, 0, 0)));
                float3 clampHi = localMean + localStd * 1.5f + localMean * 0.35f + float3(0.06f, 0.06f, 0.06f);
                centerVal = min(centerVal, clampHi);
            }
        }

        float cLum = lum(centerVal);
        float sppScale = (gSampleCount <= 16u) ? 1.8f : ((gSampleCount <= 64u) ? 1.35f : 1.0f);
        float phiSpec = max(sppScale * (0.45f + 1.5f * cRough) * (0.45f * cLum + 0.14f), 0.06f);

        float3 sumC = centerVal;
        float sumW = 1.0f;
        int step = int(gStepSize);

        [unroll]
        for (int dy = -2; dy <= 2; ++dy) {
            [unroll]
            for (int dx = -2; dx <= 2; ++dx) {
                if (dx == 0 && dy == 0) continue;
                int2 q = clamp(p + int2(dx, dy) * step, int2(0, 0), maxCoord);
                float4 qIn = gInput.Load(int3(q, 0));
                if (qIn.a < 0.5f) continue;

                float4 qND = gNormalDepth.Load(int3(q, 0));
                float4 qAlb = gAlbedo.Load(int3(q, 0));
                float3 qVal = qIn.rgb;

                float wN = pow(max(dot(cN, qND.xyz), 0.0f), gPhiNormal);
                float wD = exp(-abs(cD - qND.w) / phiD);
                float wR = exp(-abs(cRough - saturate(qAlb.a)) * 12.0f);
                float wL = exp(-abs(cLum - lum(qVal)) / phiSpec);

                float w = kKernel[abs(dx)] * kKernel[abs(dy)] * wN * wD * wR * wL;
                sumC += qVal * w;
                sumW += w;
            }
        }

        gOutput[tid.xy] = float4(max(sumC / max(sumW, 1e-6f), float3(0, 0, 0)), centerIn.a);
        return;
    }

    // =========================================================================
    // MODE 0: Multi-Pass Demodulated Diffuse A-Trous + Final Specular Combine
    // =========================================================================
    float3 safeAlb = max(centerAlb.rgb, float3(0.05f, 0.05f, 0.05f));
    float3 centerVal = (passIdx == 0u) ? (centerIn.rgb / safeAlb) : centerIn.rgb;

    if (passIdx == 0u && gSampleCount <= 32u) {
        float3 m1 = float3(0.0f, 0.0f, 0.0f);
        float3 m2 = float3(0.0f, 0.0f, 0.0f);
        float mW = 0.0f;
        [unroll]
        for (int j = -1; j <= 1; ++j) {
            [unroll]
            for (int i = -1; i <= 1; ++i) {
                int2 q = clamp(p + int2(i, j), int2(0, 0), maxCoord);
                float4 qIn = gInput.Load(int3(q, 0));
                if (qIn.a < 0.5f) continue;
                float4 qND = gNormalDepth.Load(int3(q, 0));
                float wGeo = pow(max(dot(cN, qND.xyz), 0.0f), 32.0f) * exp(-abs(cD - qND.w) / phiD);
                if (wGeo < 0.15f && (i != 0 || j != 0)) continue;
                float4 qAlb = gAlbedo.Load(int3(q, 0));
                float3 qVal = qIn.rgb / max(qAlb.rgb, float3(0.05f, 0.05f, 0.05f));
                m1 += qVal * wGeo;
                m2 += qVal * qVal * wGeo;
                mW += wGeo;
            }
        }
        if (mW > 1e-4f) {
            float3 localMean = m1 / mW;
            float3 localStd = sqrt(max(m2 / mW - localMean * localMean, float3(0, 0, 0)));
            float3 clampHi = localMean + max(localStd * 3.0f, localMean * 0.6f + float3(0.35f, 0.35f, 0.35f));
            centerVal = min(centerVal, clampHi);
        }
    }

    float cLum = lum(centerVal);
    float sppScale = (gSampleCount <= 16u)
        ? 1.60f
        : ((gSampleCount <= 64u)
            ? lerp(1.60f, 0.95f, (float(gSampleCount) - 16.0f) / 48.0f)
            : 0.72f);
    float phiC = max(sppScale * (0.35f * cLum + 0.16f), 0.08f);

    float3 sumC = centerVal;
    float sumW = 1.0f;
    int step = int(gStepSize);

    [unroll]
    for (int dy = -2; dy <= 2; ++dy) {
        [unroll]
        for (int dx = -2; dx <= 2; ++dx) {
            if (dx == 0 && dy == 0) continue;
            int2 q = clamp(p + int2(dx, dy) * step, int2(0, 0), maxCoord);
            float4 qIn = gInput.Load(int3(q, 0));
            if (qIn.a < 0.5f) continue;

            float4 qND = gNormalDepth.Load(int3(q, 0));
            float4 qAlb = gAlbedo.Load(int3(q, 0));
            float3 qSafeAlb = max(qAlb.rgb, float3(0.05f, 0.05f, 0.05f));
            float3 qVal = (passIdx == 0u) ? (qIn.rgb / qSafeAlb) : qIn.rgb;

            float wN = pow(max(dot(cN, qND.xyz), 0.0f), gPhiNormal);
            float wD = exp(-abs(cD - qND.w) / phiD);
            float wL = exp(-abs(cLum - lum(qVal)) / phiC);

            float w = kKernel[abs(dx)] * kKernel[abs(dy)] * wN * wD * wL;
            sumC += qVal * w;
            sumW += w;
        }
    }

    float3 filteredDiff = sumC / max(sumW, 1e-6f);

    if (passIdx == gTotalPasses - 1u) {
        float3 outRgb = filteredDiff * safeAlb;
        float3 denoisedSpec = gSpecTex.Load(int3(p, 0)).rgb;
        gOutput[tid.xy] = float4(max(outRgb + denoisedSpec, float3(0, 0, 0)), centerIn.a);
    } else {
        gOutput[tid.xy] = float4(max(filteredDiff, float3(0, 0, 0)), centerIn.a);
    }
}
