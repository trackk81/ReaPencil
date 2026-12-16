#ifndef RP_OSL_BRUSH_HLSLI
#define RP_OSL_BRUSH_HLSLI
#include "osl_noise.hlsli"

// The Brush Studio layout occupies five consecutive RtxWorldProjLayer records.
// All inputs are linear. Evaluate only the strongest two strokes in each cell.
struct RPBrushStamp {
    float rank;
    float coverage;
    float2 shift;
    float3 dye;
    float ridges;
};

void rpBrushPlane(float2 p, float2 dir, float aspect, float variation, float dry,
                  float seed, float blur, out float2 offset, out float3 dye, out float ridges) {
    float2 perp = float2(-dir.y, dir.x);
    float2 q = float2(dot(p, dir) / aspect, dot(p, perp));
    float2 origin = floor(q);
    RPBrushStamp top = (RPBrushStamp)0;
    top.rank = -1;
    RPBrushStamp bottom = top;

    [loop]
    for (int k = 0; k < 9; ++k) {
        float3 cell = float3(origin + float2(k % 3 - 1, k / 3 - 1), seed);
        float3 center = rpOSLCell3Color(cell);
        float2 d = q - (cell.xy + .22 + .56 * center.xy);
        float bend = (center.z - .5) * variation;
        float along = d.x + .14 * bend * d.y;
        if (abs(along) > 1.26) continue;
        float3 brush = rpOSLCell3Color(cell + float3(81,49,103));
        float across = d.y - d.x * bend + (.5 - brush.x) * .34 * d.x * d.x;
        if (abs(across) > 1.12) continue;
        float fine = rpOSLNoise2(float2(across*23 + brush.z*91, along*.69 + seed));
        float coarse = rpOSLNoise2(float2(across*7 + center.y*13, along*.46 + seed));
        float grooves = dot(float2(fine, coarse) - .5, float2(.48, .94));
        float sx = abs(along + grooves*.36*dry) / (.78 + .28*brush.x);
        float sy = abs(across) / (.51 + .33*brush.y - .07*along);
        float dist = pow(sx, 3.9) + pow(sy, 2.8) + grooves*dry*.23;
        float rank = brush.z - .087 * dist;
        if (dist >= 1 + blur || rank <= bottom.rank) continue;

        RPBrushStamp stamp;
        stamp.rank = rank;
        stamp.coverage = 1 - smoothstep(1 - blur, 1 + blur, dist);
        stamp.shift = -d.x * aspect * dir - d.y * perp;
        stamp.dye = rpOSLCell3Color(cell + float3(9,-31,73)) - .5;
        stamp.ridges = grooves;
        if (rank > top.rank) {
            bottom = top;
            top = stamp;
        } else {
            bottom = stamp;
        }
    }
    float under = (1 - top.coverage) * bottom.coverage;
    offset = bottom.shift * under + top.shift * top.coverage;
    dye = bottom.dye * under + top.dye * top.coverage;
    ridges = bottom.ridges * under + top.ridges * top.coverage;
}

float3 rpBrushUnit(float3 v, float3 fallback) {
    float n = dot(v, v);
    return n > 1.e-16 ? v * rsqrt(n) : fallback;
}

// Project a pixel to the local tangent plane. Both BrushStudio's filtering
// and BrushHatch's signed line differentials use the same camera footprint.
void rpSurfaceSteps(float3 N, float3 incident, float dist, out float3 dx, out float3 dy) {
    float w = abs(gInvViewProj[3][2]) > 1.e-6 ? dist * max(.05, abs(dot(incident, gCamFwd))) : 1;
    dx = mul(gInvViewProj, float4(2*w / max(1u,gWidth), 0, 0, 0)).xyz;
    dy = mul(gInvViewProj, float4(0, 2*w / max(1u,gHeight), 0, 0)).xyz;
    float facing = dot(incident, N);
    float3 slope = incident / (facing < 0 ? min(-.02, facing) : max(.02, facing));
    dx -= slope * dot(N, dx);
    dy -= slope * dot(N, dy);
}

float rpBrushFootprint(float3x3 toLocal, float3 N, float3 incident, float dist) {
    float3 dx, dy;
    rpSurfaceSteps(N, incident, dist, dx, dy);
    dx = mul(toLocal, dx);
    dy = mul(toLocal, dy);
    return sqrt(max(dot(dx, dx), dot(dy, dy)));
}

// The brush uses its own parameter layout in the same register file as
// ordinary OSL. Each lane mask marks fields written by a Maya input.
// An unconnected field always takes its authored value, even if a previous
// program used the same register at this hit.
float4 rpBrushMerge(float4 value, float4 fallback, uint mask) {
    return select((mask & uint4(1,2,4,8)) != 0, value, fallback);
}

void rpOSLBrush(uint first, float3 worldPos, inout float3 N, float3 rayDir, float2 uv,
                float distanceToCamera, inout uint rng, inout float3 base, inout float rough,
                inout float metal, inout float3 emission, inout bool emits, RPSurfaceDerivs derivs,
                float4 regs[16]) {
    RtxWorldProjLayer root = gProjLayers[first];
    RtxWorldProjLayer controls = gProjLayers[first + 1u];
    RtxWorldProjLayer palette = gProjLayers[first + 2u];
    float4x4 surface = gProjLayers[first + 3u].worldToProjUv;
    uint inspect = root.flags & 7u;
    float4 shape = projParamVec(controls.worldToProjUv, 0u);  // amount, size, aspect, angle
    float4 stroke = projParamVec(controls.worldToProjUv, 1u); // variation, seed, dry, feather
    float4 relief = projParamVec(controls.worldToProjUv, 2u); // strength, radius, tilt, dye
    float4 finish = projParamVec(controls.worldToProjUv, 3u); // warmth, rough, metal, map mix
    float4 material = projParamVec(surface, 0u);
    float4 light = projParamVec(surface, 1u);
    float3 supplied = projParamVec(surface, 2u).xyz;
    float3 encoded = projParamVec(surface, 3u).xyz;
    float4 upper = projParamVec(palette.worldToProjUv, 0u);
    float4 lower = projParamVec(palette.worldToProjUv, 1u);
    float4 sun = projParamVec(palette.worldToProjUv, 2u);
    float4 accent = projParamVec(palette.worldToProjUv, 3u);
    float4x4 masks = gProjLayers[first + 4u].worldToProjUv;
    float3 inputs = projParamVec(masks, 3u).xyz;
    float3 mask = controls.color;
    if (root.flags & 16u) {
        float4x4 desc = gProjLayers[first + 5u].worldToProjUv;
        uint4 maps = uint4(projParamVec(desc, 0u));
        uint4 fields = uint4(projParamVec(desc, 1u));
        uint4 knobs = uint4(projParamVec(desc, 2u));
        uint4 tints = uint4(projParamVec(desc, 3u));
        if (maps.x) root.color = regs[0].xyz;
        if (maps.y) mask = regs[1].xyz;
        if (maps.z) encoded = regs[2].xyz;
        if (maps.w) supplied = regs[3].xyz;
        if (fields.x) palette.color = regs[4].xyz;
        inputs = rpBrushMerge(regs[5], float4(inputs,0), fields.y).xyz;
        material = rpBrushMerge(regs[6], material, fields.z);
        light = rpBrushMerge(regs[7], light, fields.w);
        shape = rpBrushMerge(regs[8], shape, knobs.x);
        stroke = rpBrushMerge(regs[9], stroke, knobs.y);
        relief = rpBrushMerge(regs[10], relief, knobs.z);
        finish = rpBrushMerge(regs[11], finish, knobs.w);
        upper = rpBrushMerge(regs[12], upper, tints.x);
        lower = rpBrushMerge(regs[13], lower, tints.y);
        sun = rpBrushMerge(regs[14], sun, tints.z);
        accent = rpBrushMerge(regs[15], accent, tints.w);
    }
    if (controls.colorTexIdx >= 0) mask = sampleMatTex(controls.colorTexIdx, uv).rgb;
    float amount = saturate(shape.x * luminance(mask));
    float3 surfaceN = N;

    // Maya row vectors are transposed by the column-major structured buffer.
    // The normalized cofactor matrix retains the sign of reflected transforms.
    float3x3 toLocal = (float3x3)root.worldToProjUv;
    float3 pos = mul(root.worldToProjUv, float4(worldPos,1)).xyz;
    float3x3 cof = float3x3(cross(toLocal[1],toLocal[2]), cross(toLocal[2],toLocal[0]),
                            cross(toLocal[0],toLocal[1]));
    float3 orig = dot(supplied, supplied) > .00001 ? normalize(supplied) : N;
    float3 raw = normalize(mul(cof, orig)) * (dot(toLocal[0],cof[0]) < 0 ? -1 : 1);
    float3 n = raw;
    if (finish.w > 0) {
        if (controls.projTexIdx >= 0) encoded = sampleMatTex(controls.projTexIdx, uv).rgb;
        float3 obj = encoded * 2 - 1;
        if (dot(obj,obj) > 1.e-6) {
            obj = normalize(obj) * (dot(obj,n) < 0 ? -1 : 1);
            n = rpBrushUnit(lerp(n, obj, saturate(finish.w)), raw);
        }
    }

    float size = max(.0001, shape.y);
    float width = relief.y <= .0001 ? max(length(mul(toLocal,derivs.dPdx)), length(mul(toLocal,derivs.dPdy)))
                                     : rpBrushFootprint(toLocal, N, rayDir, distanceToCamera);
    float fw = saturate(width / size);
    float aa = 1 - smoothstep(.3, 1, fw);
    float blur = .04 + .55*stroke.w + 1.5*fw;
    float3 q = pos / size;
    float2 dir;
    sincos(radians(shape.w), dir.y, dir.x);
    float3 weights = pow(abs(raw), 7);
    weights /= max(.001, weights.x + weights.y + weights.z);
    float3 move = 0, tint = 0;
    float ridge = 0;
    [loop]
    for (uint axis = 0u; axis < 3u; ++axis) {
        float weight = axis == 0u ? weights.x : (axis == 1u ? weights.y : weights.z);
        if (weight < .008) continue;
        float2 plane = axis == 0u ? q.zy : (axis == 1u ? q.xz : q.xy);
        float2 offset;
        float3 dye;
        float grooves;
        rpBrushPlane(plane, dir, max(.2, shape.z), stroke.x, stroke.z, stroke.y + axis*117,
                     blur, offset, dye, grooves);
        float3 anchor = axis == 0u ? float3(0, offset.y, offset.x)
                      : axis == 1u ? float3(offset.x, 0, offset.y) : float3(offset, 0);
        float depth = -dot(anchor,raw);
        if (axis == 0u) anchor.x = depth / raw.x;
        else if (axis == 1u) anchor.y = depth / raw.y;
        else anchor.z = depth / raw.z;
        move += weight * anchor;
        tint += weight * dye;
        ridge += weight * grooves;
    }
    float3 correction = 0;
    if (relief.y > .0001) {
        correction = move * (size / relief.y);
    } else if (dot(supplied, supplied) <= .00001) {
        // Automatic radius. Resolve the dab's tangent displacement through
        // the local position Jacobian, then apply it to d(normalize(N)).
        // A constant normal on a planar face contributes exactly zero.
        float3 dx = mul(toLocal, derivs.dPdx);
        float3 dy = mul(toLocal, derivs.dPdy);
        float3 area = cross(dx, dy);
        float invDet = rcp(max(1.e-15, dot(area, area)));
        float ax = dot(cross(move * size, dy), area) * invDet;
        float ay = dot(cross(dx, move * size), area) * invDet;
        float3 dn = mul(cof, derivs.dNdx * ax + derivs.dNdy * ay);
        float3 unnormalized = mul(cof, orig);
        float signN = dot(toLocal[0],cof[0]) < 0 ? -1 : 1;
        correction = (dn - raw * dot(dn, raw)) * (signN / max(1.e-15, length(unnormalized)));
    }
    correction *= min(1.0, .43 / max(1.e-8, length(correction)));
    float3 jitter = tint - n * dot(n, tint);
    float3 changed = rpBrushUnit(n + aa*relief.x*((1-finish.w)*correction + relief.z*jitter), n);
    float3 painted = rpBrushUnit(lerp(raw, changed, amount), raw);
    float3 brushN = rpBrushUnit(mul(painted, toLocal), N);
    N = brushN;
    if (inspect == 5u) { emission = amount.xxx; emits = true; return; }

    float lightNoise = tint.x + .45*tint.z + .49*stroke.z*ridge;
    float warmth = tint.y + .23*ridge;
    float2 vertical;
    sincos(radians(accent.w), vertical.x, vertical.y);
    float height = (dot(pos.xy, vertical) - lower.w)/max(.001,sun.w) + .5;
    float grad = smoothstep(0, 1, height + .14*aa*lightNoise);

    if (inspect > 0u && inspect <= 3u) {
        emission = inspect == 1u ? .5 + .5*painted
                 : inspect == 2u ? saturate(tint + .5 + ridge*.2) : grad.xxx;
        emits = true;
        return;
    }
    [loop]
    for (uint mode = 0; mode < 2; ++mode) {
        float4 params = mode == 0u ? projParamVec(masks, 0u) : projParamVec(masks, 1u);
        if (params.x >= 0 && (inspect == 4u || (mode == 0u ? light.y : light.z) != 0)) {
            float curvature = evalCurvatureDXR(worldPos, surfaceN, params.x, params.y, params.z, int(mode), params.w, rng);
            if (mode == 0u) inputs.x = curvature;
            else inputs.y = curvature;
        }
    }
    float4 ao = projParamVec(masks, 2u);
    if (ao.x >= 0 && (inspect == 4u || light.z != 0)) {
        inputs.z = evalAmbientOcclusionDXR(worldPos, surfaceN, ao.x, ao.y, ao.z, ao.w > .5, rng);
    }
    float convex = saturate(inputs.x * (1 + .77*lightNoise));
    float concave = saturate(max(inputs.y, 1-inputs.z) * (1 + .54*lightNoise));
    if (inspect == 4u) {
        emission = float3(convex, 0, concave);
        emits = true;
        return;
    }

    float3 pigment = root.color;
    if (root.colorTexIdx >= 0) pigment = sampleMatTex(root.colorTexIdx, uv).rgb;
    float3 paint = pigment * max(.12, 1 + aa*relief.w*lightNoise
                                   + aa*finish.x*warmth*float3(.59,.06,-.57));
    paint += aa*finish.x*max(0, warmth)*float3(.022,.004,.008);
    paint *= lerp(1, lerp(lower.xyz, upper.xyz, grad), upper.w);
    if (material.z != 0) {
        float2 yaw, elev;
        sincos(radians(material.w), yaw.x, yaw.y);
        sincos(radians(light.x), elev.x, elev.y);
        float3 L = float3(yaw.x*elev.y, elev.x, yaw.y*elev.y);
        float key = dot(brushN, L);
        float diffuse = .62 + .23*smoothstep(-.17,-.02,key)
                            + .34*smoothstep(.3,.41,key) + .24*smoothstep(.68,.79,key);
        float glint = smoothstep(.93,.976,dot(brushN, rpBrushUnit(L - rayDir, 0)));
        paint = lerp(paint, paint*diffuse + .14*sun.xyz*glint, material.z);
    }
    paint *= lerp(1, palette.color, light.z*concave);
    paint += convex * light.y * accent.xyz * (.14 + .3*luminance(paint));
    base = lerp(pigment, max(0, paint), amount);
    rough = saturate(material.x + amount*aa*finish.y*(tint.z + .25*ridge));
    metal = saturate(material.y + amount*aa*finish.z*tint.x);
}

#endif
