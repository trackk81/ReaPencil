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

float rpOSLCell3(float3 p) {
    const uint seed = 0xdeadbeefu + 13u + 12u;
    uint3 k = asuint(int3(floor(p))) + seed;
    return float(rpOSLHash(k.x, k.y, k.z).x) * (1.0f / 4294967295.0f);
}

// RGB cellnoise appends a fourth hash key for the color channel. All
// channels therefore share the lookup3 mix of the first three keys.
float3 rpOSLCell3Color(float3 p) {
    const uint seed = 0xdeadbeefu + 13u + 16u;
    uint3 k = asuint(int3(floor(p))) + seed;
    uint a = k.x, b = k.y, c = k.z;
    a = (a - c) ^ rpOSLRot(c,  4u).x; c += b;
    b = (b - a) ^ rpOSLRot(a,  6u).x; a += c;
    c = (c - b) ^ rpOSLRot(b,  8u).x; b += a;
    a = (a - c) ^ rpOSLRot(c, 16u).x; c += b;
    b = (b - a) ^ rpOSLRot(a, 19u).x; a += c;
    c = (c - b) ^ rpOSLRot(b,  4u).x; b += a;
    return float3(rpOSLHash(a + uint4(0,1,2,0), b, c).xyz) * (1.0f / 4294967295.0f);
}

// Arnold OSL noise("uperlin", x, y), using the 2D gradient set.
float rpOSLNoise2(float2 p) {
    const uint seed = 0xdeadbeefu + 13u + 8u;
    float2 cell = floor(p);
    uint2 k = asuint(int2(cell)) + seed;
    uint4 h = rpOSLHash(k.x + uint4(0,1,0,1), k.y + uint4(0,0,1,1), seed) & 7u;
    float2 f = p - cell;
    float4 x = f.x - float4(0,1,0,1);
    float4 y = f.y - float4(0,0,1,1);
    float4 u = select(h < 4u, x, y), v = select(h < 4u, y, x);
    float4 d = select((h & 1u) != 0u, -u, u) + 2.0f * select((h & 2u) != 0u, -v, v);
    float2 fade = f*f*f * (f * (f*6.0f - 15.0f) + 10.0f);
    float2 rows = lerp(d.xz, d.yw, fade.x);
    return 0.5f + (0.5f * 0.6616f) * lerp(rows.x, rows.y, fade.y);
}

#endif
