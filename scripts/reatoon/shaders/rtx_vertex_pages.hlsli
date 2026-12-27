// One 28-byte record per original vertex. Use page-local indices so shader
// byte offsets stay below 2 GiB, including across the 4 GiB boundary.
struct RtxVertex {
    float3 pos;
    uint octNormal;
    float2 uv;
    uint uv1Half2;
};

StructuredBuffer<RtxVertex> gVertexPages[4] : register(t0, space3);

RtxVertex readSceneVertex(uint index) {
    uint page = index >> 26u;
    return gVertexPages[NonUniformResourceIndex(page)][index & 0x03ffffffu];
}
