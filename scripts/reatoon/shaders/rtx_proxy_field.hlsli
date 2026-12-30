// Emission metadata for ASS. Load() avoids filtering the numeric input
// tables. All image samples continue to use the ordinary material sampler.
static const uint kProxyField = 2048u;
static const uint kProxyLayers = 4096u;

float4 proxyData(uint id, uint x, uint y) {
    return gTextures[NonUniformResourceIndex(id)].Load(int3(x, y, 0));
}

float fieldVertex(uint id, uint uvBits, float3 L) {
    uint2 index = uint2(unpackHalf2(uvBits));
    uint x = index.x * 3u;
    float4 a = proxyData(id, x, index.y);
    float4 b = proxyData(id, x + 1u, index.y);
    float2 c = proxyData(id, x + 2u, index.y).xy;
    return dot(a, float4(1, L)) + dot(b, float4(L * L, L.x * L.y)) + dot(c, L.yx * L.z);
}

float fieldInput(uint id, uint3 coords, float3 bary, float3x3 objectFromWorld) {
    float3 dir = mul(objectFromWorld, proxyData(id, 0, 0).xyz);
    float3 L = float3(dot(proxyData(id, 3, 0).xyz, dir),
                      dot(proxyData(id, 4, 0).xyz, dir),
                      dot(proxyData(id, 5, 0).xyz, dir));
    L *= rsqrt(max(dot(L,L), 1.e-25f));
    float3 value = float3(fieldVertex(id, coords.x, L), fieldVertex(id, coords.y, L),
                          fieldVertex(id, coords.z, L));
    return saturate(dot(value, bary));
}

float projectedNoise(uint tex, float2 p) {
    // Integer lattice of the local SDK's scalar UV noise. This period is
    // in noise coordinates, independent of the projected texture's wrap.
    uint2 a = uint2(int2(floor(p)) & 255);
    uint2 b = (a + 1u) & 255u;
    float2 f = frac(p);
    float2 t = f*f*f*(f*(6.f*f - 15.f) + 10.f);
    float n00 = dot(proxyData(tex, a.x, a.y).xy, f);
    float n10 = dot(proxyData(tex, b.x, a.y).xy, f - float2(1, 0));
    float n01 = dot(proxyData(tex, a.x, b.y).xy, f - float2(0, 1));
    float n11 = dot(proxyData(tex, b.x, b.y).xy, f - 1.f);
    return lerp(lerp(n00, n10, t.x), lerp(n01, n11, t.x), t.y);
}

float3 proxyOperand(uint id, uint row, float2 uv, float3 position) {
    float4 spec = proxyData(id, 0, row);
    if (spec.z > 0.f) {
        float4 u = proxyData(id, 2, row) + proxyData(id, 4, row);
        float4 v = proxyData(id, 3, row) + proxyData(id, 5, row);
        uv = .5f * (float2(dot(u, float4(position,1)), dot(v, float4(position,1))) + 1.f);
    }
    if (spec.w > 0.f) {
        float4 map = proxyData(id, 1, row) + proxyData(id, 6, row);
        float4 delta = proxyData(id, 7, row);
        float noise = projectedNoise(uint(spec.w) - 1u, uv * map.xy + map.zw);
        uv += delta.xy * (.5f + .5f * noise) + delta.zw;
    }
    float4 value;
    if (spec.x < 0.f) value = proxyData(id, 1, row);
    else value = sampleMatTex(int(spec.x), uv);
    if (spec.y >= 0) return value[min(uint(spec.y),3u)].xxx;
    return value.rgb;
}

float3 proxyLayers(uint id, float2 uv, float3 position) {
    float2 info = proxyData(id, 0, 0).xy;
    float3 color = 0;
    [loop] for (uint i = 0; i < min(uint(info.x), 8u); ++i) {
        float3 next = proxyOperand(id, 1u + 2u * i, uv, position);
        float mix = proxyOperand(id, 2u + 2u * i, uv, position).r;
        color = lerp(color, next, saturate(mix));
    }
    return info.y > 0 ? saturate(color) : color;
}
