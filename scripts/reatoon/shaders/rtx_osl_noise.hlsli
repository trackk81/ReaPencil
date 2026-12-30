#ifndef RP_OSL_NOISE_HLSLI
#define RP_OSL_NOISE_HLSLI
// Coordinate hashing and gradient conventions for OSL, mirrored in osl_noise.py.
// Keep this shared by the VM, JIT and inline ray-query opacity path.
uint rpTurn(uint v, uint n) { return (v << n) | (v >> (32u - n)); }
uint rpLattice(uint3 key, uint dim, uint channel, bool appendChannel) {
    uint seed = 0xdeadbeefu + 13u + 4u * (dim + (appendChannel ? 1u : 0u));
    uint a = seed + key.x;
    uint b = seed + (dim > 1u ? key.y : channel);
    uint c = seed + (dim > 2u ? key.z : (dim == 2u ? channel : 0u));
    if (appendChannel && dim == 3u) {
        a = (a-c) ^ rpTurn(c,4);  c += b;
        b = (b-a) ^ rpTurn(a,6);  a += c;
        c = (c-b) ^ rpTurn(b,8);  b += a;
        a = (a-c) ^ rpTurn(c,16); c += b;
        b = (b-a) ^ rpTurn(a,19); a += c;
        c = (c-b) ^ rpTurn(b,4);  b += a;
        a += channel;
    }
    c = (c ^ b) - rpTurn(b,14);
    a = (a ^ c) - rpTurn(c,11);
    b = (b ^ a) - rpTurn(a,25);
    c = (c ^ b) - rpTurn(b,16);
    a = (a ^ c) - rpTurn(c,4);
    b = (b ^ a) - rpTurn(a,14);
    return (c ^ b) - rpTurn(b,24);
}

float rpGradient(uint h, float3 d, uint dim) {
    h &= 15u;
    if (dim == 1u) return (float)((h & 7u) + 1u) * ((h & 8u) ? -d.x : d.x);
    float a = h < 8u ? d.x : d.y;
    float b = h < 4u ? d.y : (h == 12u || h == 14u ? d.x : d.z);
    if (dim == 2u) {
        a = (h & 4u) ? d.y : d.x;
        b = 2.0f * ((h & 4u) ? d.x : d.y);
    }
    return ((h & 1u) ? -a : a) + ((h & 2u) ? -b : b);
}

float3 rpCorner(int3 cell, float3 f, int3 delta, uint dim, bool rgb) {
    uint h = rpLattice(uint3(cell + delta), dim, 0u, false);
    float3 d = f - float3(delta);
    float r = rpGradient(h, d, dim);
    return rgb ? float3(r, rpGradient(h >> 8u,d,dim), rpGradient(h >> 16u,d,dim)) : r.xxx;
}

float3 rpPlane(int3 cell, float3 f, float2 w, uint dim, bool rgb, int z) {
    float3 a = lerp(rpCorner(cell,f,int3(0,0,z),dim,rgb),
                    rpCorner(cell,f,int3(1,0,z),dim,rgb),w.x);
    if (dim == 1u) return a;
    float3 b = lerp(rpCorner(cell,f,int3(0,1,z),dim,rgb),
                    rpCorner(cell,f,int3(1,1,z),dim,rgb),w.x);
    return lerp(a,b,w.y);
}

float3 oslNoiseEval(float3 p, uint dim, uint kind, bool rgb) {
    if (kind == 2u || kind == 5u) {
        uint3 key = kind == 2u ? uint3(int3(floor(p))) : asuint(p);
        uint h = rpLattice(key,dim,0u,rgb);
        uint3 bits = rgb ? uint3(h, rpLattice(key,dim,1u,true), rpLattice(key,dim,2u,true)) : h.xxx;
        return float3(bits) * (1.0f / 4294967295.0f);
    }
    int3 cell = int3(floor(p));
    float3 f = p - float3(cell);
    float3 w = f*f*f*(10.0f + f*(6.0f*f - 15.0f));
    float3 v = rpPlane(cell,f,w.xy,dim,rgb,0);
    if (dim == 3u) v = lerp(v,rpPlane(cell,f,w.xy,dim,rgb,1),w.z);
    v *= dim == 1u ? 0.25f : dim == 2u ? 0.6616f : 0.982f;
    return (kind == 1u || kind == 4u) ? 0.5f + 0.5f * v : v;
}
#endif
