// ReaPencil Dual-Channel Multi-Pass A-Trous Denoiser (CS 6.5)
//   Mode 1 (passIndex & 0x100): Multi-pass firefly-clamped Specular A-Trous (rough < 0.04 mirrors untouched!)
//   Mode 0 (passIndex < 0x100): Multi-pass demodulated Diffuse A-Trous + final combine with denoised gSpecTex

cbuffer DenoiseCB : register(b0) {
    uint gWidth;
    uint gHeight;
    uint gStepSize;
    uint gSampleCount;   // 0 = denoise OFF (raw diff + spec combine)
    uint gPassIndex;     // low 8 bits = pass idx, bit 8 (0x100) = specular pass mode
    uint gTotalPasses;
    float gPhiColor;
    float gPhiNormal;
};

Texture2D<float4> gInput : register(t0);
Texture2D<float4> gAlbedo : register(t1);       // rgb = firstAlbedo, a = firstRoughness
Texture2D<float4> gNormalDepth : register(t2);  // xyz = shadN, w = linearDepth
Texture2D<float4> gSpecTex : register(t3);      // denoised (or raw) specular for final combine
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
