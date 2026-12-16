#ifndef RP_BRUSH_HATCH_HLSLI
#define RP_BRUSH_HATCH_HLSLI
#include "osl_noise.hlsli"

// BrushHatch 1.1. The mapping is linear, so the caller can also use it to
// transform position and UV differentials into one-pixel filter footprints.
float3 rpHatchUnit(float3 v) {
    float len2 = dot(v, v);
    return len2 > 1.e-16 ? v * rsqrt(len2) : 0;
}

float2 rpHatchCoord(float3 objPos, float3 cameraXObj, float3 cameraYObj,
                    float2 uv, float unit, int mode) {
    if (mode == 3) return float2(objPos.x, -objPos.z);
    if (mode == 2) return uv * unit * 25;
    if (mode == 1) return float2(dot(objPos, rpHatchUnit(cameraXObj)),
                                 dot(objPos, rpHatchUnit(cameraYObj)));
    return objPos.xy + float2(.13, -.09) * objPos.z;
}

// BrushHatch 1.2 uses a pair of directional AO inputs. For a sharp
// directional source the same closest-hit ray supplies both masks.
float rpHatchDistance(float3 pos, float3 L, float nearClip, float farClip) {
    RayDesc ray;
    ray.Origin = pos;
    ray.Direction = L;
    ray.TMin = max(nearClip, .0001);
    ray.TMax = max(farClip, ray.TMin + .0001);
    RayQuery<RAY_FLAG_FORCE_OPAQUE | RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> q;
    q.TraceRayInline(gScene, RAY_FLAG_NONE, 0x02u, ray);
    q.Proceed();
    return q.CommittedStatus() == COMMITTED_TRIANGLE_HIT ? q.CommittedRayT() : 1.e20;
}

float4 rpHatchCast(float3 pos, float3 Ng, float3 direction, float4x4 inputs, inout uint rng) {
    float4 options = projParamVec(inputs, 0u); // strength, crossing, enabled, spread
    float4 limits = projParamVec(inputs, 1u);  // far, near range, minimum, falloff
    float3 L = rpHatchUnit(direction);
    if (options.z < .5 || dot(Ng, L) <= 0) return float4(0, 0, options.xy);
    float d = rpHatchDistance(pos, L, limits.z, max(limits.x, limits.y));
    float proximity = d < limits.y ? exp(-limits.w * d) : 0;
    float blocked = d < limits.x ? 1 : 0;
    if (options.w > .00001) {
        float3 T, B;
        buildOrthonormalBasis(L, T, B);
        float2 xi = rand2(rng);
        float r = sqrt(xi.x) * sin(min(1, options.w)*1.57079633);
        float3 delta = r * (T*cos(TWO_PI*xi.y) + B*sin(TWO_PI*xi.y));
        float3 center = L * sqrt(saturate(1-r*r));
        float d0 = rpHatchDistance(pos, center+delta, limits.z, limits.x);
        float d1 = rpHatchDistance(pos, center-delta, limits.z, limits.x);
        blocked = (d0 < limits.x ? .5 : 0) + (d1 < limits.x ? .5 : 0);
    }
    return float4(blocked, proximity, options.xy);
}

// Integral of a unit-period rectangular pulse, including negative rows.
float rpHatchIntegral(float x, float duty) {
    float whole = floor(x);
    return whole * duty + min(x - whole, duty);
}

float rpHatchLine(float2 coord, float2 coordDx, float2 coordDy, float spacing,
                  float angle, float size, float wobble, float salt) {
    float2 along = float2(cos(angle), sin(angle));
    float2 across = float2(-along.y, along.x);
    float2 p = coord / spacing;
    float s = dot(p, along);
    float t = dot(p, across);
    float row = floor(t + .5);
    float r = rpOSLCell(row, salt);
    float bend = rpOSLNoise2(float2(s * .29, row + salt));
    float chatter = rpOSLNoise2(float2(s * 1.57, row + salt + 100));
    float phase = t + wobble * ((r - .5) * .28 + (bend - .5) * .42 + (chatter - .5) * .16);
    float pressure = rpOSLNoise2(float2(s * .75 + 31, row + salt));
    float grain = rpOSLNoise(float3(s * 3.7, t * 4.9, salt));
    float duty = clamp(size * (1 + wobble * (.42 * (r - .5) + 1.26 * (pressure - .5)
                                           + .58 * (grain - .5))), 0, .72);

    // Filter across the continuous line axis before applying the row index.
    float width = max(.045, (abs(dot(coordDx, across)) + abs(dot(coordDy, across))) / spacing);
    float area = rpHatchIntegral(phase + .5 * (duty + width), duty)
               - rpHatchIntegral(phase + .5 * (duty - width), duty);
    float ink = lerp(saturate(area / width), size, smoothstep(.55, 1.65, width));
    return ink * saturate(1 - wobble * (.72 * smoothstep(.61, .87, pressure) + .16 * (1 - grain)));
}

// geom and paintedNormal are the world shading normals before and after paint.
// A: light direction, amount. B: spacing, brush unit, width, angle (degrees).
// C: cross angle, start, softness, cross start. D: cross amount, wobble, follow normal, rim.
float rpHatchCoverage(float3 geom, float3 paintedNormal, float3 wi, float3 objPos,
                      float3 cameraXObj, float3 cameraYObj, float2 uv,
                      float2 coordDx, float2 coordDy, float4 A, float4 B, float4 C, float4 D,
                      int spaceMode, int inspectMode, int hatchMode, float4 masks) {
    geom = rpHatchUnit(geom);
    float3 n = geom;
    if (dot(paintedNormal, paintedNormal) > 1.e-10)
        n = rpHatchUnit(lerp(geom, normalize(paintedNormal), D.z));
    float nl = clamp(dot(n, rpHatchUnit(A.xyz)), -1, 1);
    if (inspectMode == 2) return .5 - .5 * nl;
    if (inspectMode == 3) return masks.x;
    if (inspectMode == 4) return masks.x * masks.y;
    if (A.w <= 0) return 0;

    float soft = max(.001, C.z);
    float shade = 1 - smoothstep(C.y - soft, C.y + soft, nl);
    float deep = (1 - smoothstep(C.w - soft, C.w + soft, nl)) * shade;
    float weight = 1 - smoothstep(-.56, .43, nl);
    if (hatchMode > 0) {
        float castShade = masks.x * masks.z;
        float crossed = castShade * masks.w * (.23 + .77 * smoothstep(.05, .65, masks.y));
        float pressure = .37 + .63 * masks.y;
        shade = hatchMode == 1 ? castShade : max(shade, castShade);
        deep = hatchMode == 1 ? crossed : max(deep, crossed);
        weight = hatchMode == 1 ? pressure : max(weight, pressure * castShade);
    }
    float spacing = max(.00001, B.x * B.y);
    float2 coord = rpHatchCoord(objPos, cameraXObj, cameraYObj, uv, B.y, spaceMode);
    float unmarked = 1;
    [loop]
    for (int layer = 0; layer < 2; ++layer) {
        float strength = layer == 0 ? shade : deep * D.x;
        if (strength <= .0001) continue;
        float period = layer == 0 ? spacing : 1.12 * spacing;
        float angle = radians(layer == 0 ? B.w : C.x);
        float size = B.z * ((layer == 0 ? .7 : .57) + .56 * weight);
        float salt = layer == 0 ? 7 : 103;
        unmarked *= 1 - strength * rpHatchLine(coord, coordDx, coordDy, period,
                                                angle, size, D.y, salt);
    }
    if (D.w > 0 && hatchMode != 1) {
        float nv = abs(dot(geom, rpHatchUnit(wi)));
        float j = rpOSLNoise(objPos / spacing);
        unmarked *= smoothstep(.72 * D.w, 1.19 * D.w, nv + D.w * D.y * .6 * (j - .5));
    }
    return saturate(A.w * (1 - unmarked));
}
#endif
