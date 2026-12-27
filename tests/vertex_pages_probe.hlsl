// Each lane must read its own page, even when its triangle straddles a boundary.
#include "rtx_vertex_pages.hlsli"
RaytracingAccelerationStructure scene : register(t0);
StructuredBuffer<uint> indices : register(t1);
StructuredBuffer<uint> firstTri : register(t2);
cbuffer Settings : register(b0) { uint gap; }
RWStructuredBuffer<uint> result : register(u0);
[numthreads(16,1,1)]
void main(uint lane : SV_GroupIndex) {
    if (lane < 12) {
        RtxVertex v = readSceneVertex(indices[lane+(lane>=6?3*gap:0)]);
        result[lane] = v.uv1Half2;
    } else {
        uint tri = lane - 12;
        RayDesc ray = {float3(tri * 4.f, 0.f, 1.f), 0.f, float3(0.f,0.f,-1.f), 2.f};
        RayQuery<RAY_FLAG_FORCE_OPAQUE> q;
        q.TraceRayInline(scene, RAY_FLAG_NONE, 1, ray);
        while(q.Proceed()) {}
        result[lane] = q.CommittedStatus() == COMMITTED_TRIANGLE_HIT ? firstTri[q.CommittedInstanceID()]+q.CommittedPrimitiveIndex()+1 : 0;
    }
}
