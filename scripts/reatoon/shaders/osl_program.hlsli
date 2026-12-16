#ifndef RP_OSL_PROGRAM_HLSLI
#define RP_OSL_PROGRAM_HLSLI

// Bytecode ABI shared with osl_compiler.py. All scalar registers are splats.
// The four 4-float instructions in a layer each start with a 23-bit integer
// stored as a numeric float. The remaining lanes carry constants or a texture.
float3 rpProgramDiv(float3 a, float3 b) {
    return select(b == 0, 0.0f, a / select(b == 0, 1.0f, b));
}

float3 rpOslHsv(float3 rgb) {
    float peak = max(rgb.x, max(rgb.y, rgb.z));
    float range = peak - min(rgb.x, min(rgb.y, rgb.z));
    if (range <= 0 || peak <= 0) return float3(0, 0, peak);
    float hue = peak == rgb.x ? (rgb.y - rgb.z) / range :
                peak == rgb.y ? 2.0f + (rgb.z - rgb.x) / range :
                                4.0f + (rgb.x - rgb.y) / range;
    return float3(frac(hue / 6.0f), range / peak, peak);
}

float3 rpOslRgb(float3 hsv) {
    float3 hue = abs(frac(hsv.x + float3(0, 2.0f/3, 1.0f/3)) * 6 - 3);
    return hsv.z * lerp(float3(1, 1, 1), saturate(hue - 1), max(0.0f, hsv.y));
}

float3 rpProgramPow(float3 a, float3 b) {
    // HLSL pow has undefined results for negative bases and zero to zero.
    float3 magnitude = pow(select(a == 0, 1.0f, abs(a)), b);
    float3 signedValue = select(fmod(abs(b), 2.0f) == 1, -magnitude, magnitude);
    float3 negative = select(b == trunc(b), signedValue, 0.0f);
    return select(a == 0, select(b == 0, 1.0f, 0.0f), select(a < 0, negative, magnitude));
}

// A dynamic matrix column subscript causes DXC to spill four copies of the
// matrix per instruction. Fixed column reads keep the dispatch loop small.
float4 rpProgramWord(uint layer, uint lane) {
    switch (lane) {
        case 0u: return projParamVec(gProjLayers[layer].worldToProjUv, 0u);
        case 1u: return projParamVec(gProjLayers[layer].worldToProjUv, 1u);
        case 2u: return projParamVec(gProjLayers[layer].worldToProjUv, 2u);
        default: return projParamVec(gProjLayers[layer].worldToProjUv, 3u);
    }
}

void rpOSLProgram(
    uint first, uint count, float3 P, inout float3 N, float3 I, float3 Ng,
    bool frontFace, float2 uv, inout float3 base, inout float rough,
    inout float metal, inout float specWeight, inout float3 emission,
    inout bool emits, inout float3 specColor, RPSurfaceDerivs derivs, inout float4 regs[16]
) {
    uint start = first + 1u + (gProjLayers[first].flags & 1u);
    // Registers survive graph input reads and numeric block boundaries.
    // Only the last block can contain surface output stores.
    float3 outputNormal = N;
    [loop]
    for (uint pc = 0; pc < min(count, 128u); ++pc) {
        float4 word = rpProgramWord(start + (pc >> 2u), pc & 3u);
        uint bits = uint(word.x);
        uint op = bits & 127u;
        uint dst = (bits >> 7u) & 15u;
        // The register allocator can reuse a dying input as the destination.
        float3 a = regs[(bits >> 11u) & 15u].xyz;
        float3 b = regs[(bits >> 15u) & 15u].xyz;
        float3 c = regs[(bits >> 19u) & 15u].xyz;

        if (op >= 100u) {
            // Output stores never clobber a register. All consumers of N
            // read the original shading normal, independent of store order.
            if (!all(isfinite(a))) continue;
            switch (op) {
                case 100u: base = a; break;
                case 101u: metal = saturate(a.x); break;
                case 102u: rough = saturate(a.x); break;
                case 103u: specWeight = saturate(a.x); break;
                case 104u:
                    if (dot(a, a) > 1e-20f) outputNormal = normalize(a);
                    break;
                case 105u: emission = a; emits = true; break;
                case 106u: specColor = a; break;
            }
            continue;
        }

        float3 result;
        switch (op) {
            case 1u: result = word.yzw; break;
            case 2u: {
                // A differential texture read offsets the original UV by
                // one surface step instead of sampling a baked image.
                float4 texel = sampleMatTex(int(word.y), word.w == 0 ? uv : uv + a.xy);
                result = word.z < 0 ? texel.rgb : word.z == 0 ? texel.rrr :
                         word.z == 1 ? texel.ggg : word.z == 2 ? texel.bbb : texel.aaa;
                break;
            }
            case 3u: result = P; break;
            case 4u: result = N; break;
            case 5u: result = I; break;
            case 6u: result = Ng; break;
            case 7u: result = uv.x; break;
            case 8u: result = uv.y; break;
            case 9u: result = frontFace ? 0 : 1; break;
            case 10u: result = a + b; break;
            case 11u: result = a - b; break;
            case 12u: result = a * b; break;
            case 13u: result = rpProgramDiv(a, b); break;
            case 14u: result = a - b * floor(rpProgramDiv(a, b)); break;
            case 15u: result = -a; break;
            case 16u: result = rpProgramPow(a, b); break;
            case 17u: result = min(a, b); break;
            case 18u: result = max(a, b); break;
            case 19u: result = abs(a); break;
            case 20u: result = sqrt(max(0.0f, a)); break;
            case 21u: result = floor(a); break;
            case 22u: result = ceil(a); break;
            case 23u: result = sin(a); break;
            case 24u: result = cos(a); break;
            case 25u: result = tan(a); break;
            case 26u: result = exp(a); break;
            case 27u: result = log(max(a, 1.17549435e-38f)); break;
            case 28u: result = sign(a); break;
            case 29u: result = dot(a, b); break;
            case 30u: result = cross(a, b); break;
            case 31u: result = length(a); break;
            case 32u: result = a * rsqrt(max(dot(a, a), 1e-32f)); break;
            case 33u: result = distance(a, b); break;
            case 34u: result = lerp(a, b, c); break;
            case 35u: result = min(max(a, b), c); break;
            case 36u: {
                float3 t = saturate(rpProgramDiv(c - a, b - a));
                result = select(b <= a, step(a, c), t * t * (3.0f - 2.0f * t));
                break;
            }
            case 37u: result = step(a, b); break;
            case 38u: result = float3(a.x, b.x, c.x); break;
            case 39u: result = a.x; break;
            case 40u: result = a.y; break;
            case 41u: result = a.z; break;
            case 42u: result = a.x != 0 ? b : c; break;
            case 43u: result = a.x < b.x; break;
            case 44u: result = a.x <= b.x; break;
            case 45u: result = a.x > b.x; break;
            case 46u: result = a.x >= b.x; break;
            case 47u: result = all(a == b); break;
            case 48u: result = any(a != b); break;
            case 49u: result = all(a == 0); break;
            case 50u: result = rpOSLNoise(a); break;
            case 51u: result = 2.0f * rpOSLNoise(a) - 1.0f; break;
            case 52u: result = rpOSLCell(a.x, b.x); break;
            case 53u: result = rpOSLNoise2(float2(a.x, b.x)); break;
            case 54u: result = 2.0f * rpOSLNoise2(float2(a.x, b.x)) - 1.0f; break;
            case 55u: result = dot(a, float3(0.2126f, 0.7152f, 0.0722f)); break;
            case 56u: result = reflect(a, b); break;
            case 57u: result = radians(a); break;
            case 58u: result = degrees(a); break;
            case 59u: result = atan(a); break;
            case 60u: case 61u: case 62u:
            case 63u: case 64u: case 65u: {
                // Each Maya row is one HLSL column. Normals use the inverse
                // transpose, without discarding their original magnitude.
                bool isNormal = op == 62u || op == 65u;
                uint offset = uint((op >= 63u) != isNormal);
                float4x4 m = gProjLayers[first + offset].worldToProjUv;
                if (isNormal) result = mul(a, (float3x3)m);
                else result = mul(m, float4(a, op == 60u || op == 63u ? 1.0f : 0.0f)).xyz;
                break;
            }
            case 66u: result = atan2(a, select(abs(a) + abs(b) == 0, 1.0f, b)); break;
            case 67u: result = asin(clamp(a, -1.0f, 1.0f)); break;
            case 68u: result = acos(clamp(a, -1.0f, 1.0f)); break;
            case 69u: result = trunc(a); break;
            case 70u: result = sign(a) * floor(abs(a) + 0.5f); break;
            case 71u: result = log2(max(a, 1.17549435e-38f)); break;
            case 72u: result = exp2(a); break;
            case 73u: result = rpOSLCell3Color(a); break;
            case 74u: result = rpOSLCell3(a); break;
            // OSL texture() arguments are coordinates at this shading point.
            // The image is the original asset, never a sampled shading graph.
            case 75u: {
                float2 coord = float2(a.x, b.x);
                if (word.z == 0 && (any(coord < 0) || any(coord > 1))) result = 0;
                else {
                    if (word.z == 1) coord = frac(coord);
                    if (word.z == 2) coord = 1 - abs(frac(coord * 0.5f) * 2 - 1);
                    if (word.z != 1) coord = clamp(coord, 0, 0.999999f);
                    result = sampleMatTex(int(word.y), coord).rgb;
                }
                break;
            }
            case 76u: result = dot(c, b) > 0 ? -a : a; break;
            case 77u: result = refract(a, b, c.x); break;
            case 78u: result = rpOslRgb(a); break;
            case 79u: result = rpOslHsv(a); break;
            case 80u: result = log10(max(a, 1.17549435e-38f)); break;
            case 81u: result = select(a > 0, rsqrt(max(a, 1.17549435e-38f)), 0.0f); break;
            case 82u: result = sinh(a); break;
            case 83u: result = cosh(a); break;
            case 84u: result = tanh(a); break;
            case 85u: result = a - b * trunc(rpProgramDiv(a, b)); break;
            case 86u: result = isnan(a.x); break;
            case 87u: result = isinf(a.x); break;
            case 88u: result = isfinite(a.x); break;
            case 89u: result = select(c != 0, b, a); break;
            // The compiler expands the chain rule into ordinary bytecode.
            // Only leaf derivatives require these per-hit register loads.
            case 90u: result = derivs.dPdx; break;
            case 91u: result = derivs.dPdy; break;
            case 92u: result = derivs.dNdx; break;
            case 93u: result = derivs.dNdy; break;
            case 94u: result = derivs.dIdx; break;
            case 95u: result = derivs.dIdy; break;
            case 96u: result = float3(derivs.dUVdx, 0); break;
            case 97u: result = float3(derivs.dUVdy, 0); break;
            default: return;
        }
        regs[dst] = float4(result, 0);
    }
    N = outputNormal;
}

#endif
