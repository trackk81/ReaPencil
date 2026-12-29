// Trace a click box against the exact same acceleration structures as the preview.
// Each thread writes one geometric hit. The CPU resolves split BLAS parts to
// Maya objects and yields ambiguous clicks to Maya's own selection tests.
cbuffer CursorRay : register(b0)
{
    float3 origin;  float radius;
    float3 span;    float pad1;
    float3 originX; float pad2;
    float3 originY; float pad3;
    float3 spanX;   float pad4;
    float3 spanY;   float pad5;
};
RaytracingAccelerationStructure scene : register(t0);
StructuredBuffer<uint> firstTriangle : register(t1);
StructuredBuffer<uint> triangleMaterial : register(t2);
RWByteAddressBuffer hit : register(u0);
groupshared uint2 centerHit;
groupshared float centerDepth;
groupshared float centerFootprint;

[RootSignature("RootConstants(num32BitConstants=24, b0), SRV(t0), SRV(t1), SRV(t2), UAV(u0)")]
[numthreads(17, 17, 1)]
void main(uint3 tid : SV_GroupThreadID, uint i : SV_GroupIndex)
{
    float2 offset = (float2(tid.xy) - 8.0) * (radius * 0.125);
    float3 delta = span + offset.x * spanX + offset.y * spanY;
    RayDesc ray;
    ray.Origin = origin + offset.x * originX + offset.y * originY;
    ray.TMin = 0;
    ray.TMax = length(delta);
    ray.Direction = delta / ray.TMax;
    RayQuery<RAY_FLAG_NONE> query;
    query.TraceRayInline(scene, RAY_FLAG_FORCE_OPAQUE, 1u, ray);
    while (query.Proceed()) {}
    uint2 result = 0;
    float t = 0.0;
    float footprint = 0.0;
    if (query.CommittedStatus() == COMMITTED_TRIANGLE_HIT)
    {
        uint slot = query.CommittedInstanceID();
        uint tri = firstTriangle[slot] + query.CommittedPrimitiveIndex();
        result = uint2(slot + 1u, triangleMaterial[tri]);
        t = query.CommittedRayT();
        float scale = t / ray.TMax;
        footprint = max(length(originX + scale * spanX), length(originY + scale * spanY));
        // Maya may choose either layer on overlapping or closely stacked
        // surfaces. Test the center and edges at the scale of the click box.
        // Include both origin and direction deltas for orthographic cameras.
        if ((tid.x % 8u) == 0u && (tid.y % 8u) == 0u)
        {
            float eps = max(max(1e-5, 2e-6 * abs(t)), radius * footprint);
            ray.TMin = max(0.0, t - eps);
            ray.TMax = t + eps;
            RayQuery<RAY_FLAG_NONE> layer;
            layer.TraceRayInline(scene, RAY_FLAG_FORCE_NON_OPAQUE, 1u, ray);
            while (layer.Proceed())
            {
                if (layer.CandidateType() != CANDIDATE_NON_OPAQUE_TRIANGLE) continue;
                uint candidate = layer.CandidateInstanceID();
                uint face = firstTriangle[candidate] + layer.CandidatePrimitiveIndex();
                if (candidate != slot || (triangleMaterial[face] >> 16) != (result.y >> 16))
                {
                    result = 0;
                    break;
                }
            }
        }
    }
    if (i == 144u)
    {
        centerHit = result;
        centerDepth = t;
        centerFootprint = footprint;
    }
    GroupMemoryBarrierWithGroupSync();

    // Require unanimous ownership of the inner half of the box. A more
    // distant background only in the outer band cannot occlude the center.
    // Keep closer silhouettes, near layers, gaps and center ties ambiguous.
    float separation = max(2e-6 * abs(centerDepth), 2.0 * radius * max(footprint, centerFootprint));
    bool outerBand = max(abs(offset.x), abs(offset.y)) > 0.5 * radius;
    if (centerHit.x != 0u && outerBand && t > centerDepth + separation)
        result = centerHit;
    hit.Store2(i * 8u, result);
}
