#ifndef RP_OSL_NOISE_HLSLI
#define RP_OSL_NOISE_HLSLI

// Scalar OSL cellnoise(x,y) and noise("uperlin", point). Use the lookup3
// finalizer on the integer lattice, with the OSL seed and dimension count.
uint4 rpOSLRot(uint4 x, uint r) {
    return (x << r) | (x >> (32u - r));
}

uint4 rpOSLHash(uint4 a, uint4 b, uint4 c) {
    c = (c ^ b) - rpOSLRot(b, 14u);
    a = (a ^ c) - rpOSLRot(c, 11u);
    b = (b ^ a) - rpOSLRot(a, 25u);
    c = (c ^ b) - rpOSLRot(b, 16u);
    a = (a ^ c) - rpOSLRot(c,  4u);
    b = (b ^ a) - rpOSLRot(a, 14u);
    return (c ^ b) - rpOSLRot(b, 24u);
}

float rpOSLCell(float x, float y) {
    const uint seed = 0xdeadbeefu + 13u + 8u;
    uint2 ij = asuint(int2(floor(float2(x,y)))) + seed;
    return float(rpOSLHash(ij.x, ij.y, seed).x) * (1.0f / 4294967295.0f);
}

// Four gradients in XY order 00, 10, 01, 11 on one Z slice.
float rpOSLSlice(uint3 cell, float3 p, float2 fade) {
    uint4 h = rpOSLHash(cell.x + uint4(0,1,0,1), cell.y + uint4(0,0,1,1), cell.z) & 15u;
    float4 x = p.x - float4(0,1,0,1);
    float4 y = p.y - float4(0,0,1,1);
    float4 u = select(h < 8u, x, y);
    float4 v = select(h < 4u, y, select((h & 13u) == 12u, x, p.zzzz));
    float4 d = select((h & 1u) != 0u, -u, u) + select((h & 2u) != 0u, -v, v);
    float2 rows = lerp(d.xz, d.yw, fade.x);
    return lerp(rows.x, rows.y, fade.y);
}

float rpOSLNoise(float3 p) {
    const uint seed = 0xdeadbeefu + 13u + 12u;
    float3 base = floor(p);
    uint3 cell = asuint(int3(base)) + seed;
    float3 f = p - base;
    float3 fade = f*f*f * (f * (f*6.0f - 15.0f) + 10.0f);
    float lo = rpOSLSlice(cell, f, fade.xy);
    float hi = rpOSLSlice(cell + uint3(0,0,1), f - float3(0,0,1), fade.xy);
    return 0.5f + (0.5f * 0.982f) * lerp(lo, hi, fade.z);
}

#endif
