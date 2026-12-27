// Shared one-sample integrator fragments are expanded by tools/build_wavefront.py.
// One live path per pixel. Queue 0/1 alternate, queue 2 feeds lighting.
// Each path can contribute to the next queue once, from the last stage handling it.
struct State {
@fields@
    uint analyticCount;
    uint shadowTotal;
    bool giEligible;
    float3 giOrigin;
};
struct MaterialWork { EvalMat em; float effClamp; };
RWStructuredBuffer<State> paths : register(u12);
RWStructuredBuffer<SurfaceHit> hits : register(u13);
RWStructuredBuffer<MaterialWork> surfaces : register(u14);
uint2 pixelOf(uint id) { return uint2(id%gWidth,id/gWidth); }
void resumePath(inout State state,uint id) {
    if(!state.justCrossedVol) ++state.bounce;
    state.justCrossedVol=false;
    if(state.bounce<gMaxBounces && wfIter+1<gMaxBounces+10) enqueue(1-(wfIter&1),id);
}
[numthreads(8,8,1)]
void Generate(uint3 tid:SV_DispatchThreadID) {
@init@
    uint id=tid.y*gWidth+tid.x;
    State state=(State)0;
@save@
    paths[id]=state;
    queues[queueBase(0)+id]=id;
    if(!id) {
        queues[0]=gWidth*gHeight;
        queues[7]=queues[8]=queues[9]=0;
    }
    if(wfMode) history[wfBank*gWidth*gHeight+id]=(History)0;
}
[numthreads(64,1,1)]
void Intersect(uint i:SV_DispatchThreadID) {
    uint q=wfIter&1;

    if(i>=queues[q])return;
    uint id=queues[queueBase(q)+i];
    uint seed=paths[id].rng;
    SurfaceHit h=traceClosest(paths[id].rayOrig,paths[id].rayDir,paths[id].bounce?4u:1u,seed);
    paths[id].rng=seed;
    bool boundary=false;
    if(h.valid) boundary=(gMaterials[h.matId].flags&128u)!=0;
    bool inside=paths[id].inVolMesh;
    // The integrator crosses an empty entry before fog or interior scattering.
    // Occupied segments still need integration up to their exit surface.
    if(boundary && !inside){
        paths[id].inVolMesh=h.frontFace;
        if(h.frontFace) paths[id].volMeshMatId=h.matId | (probeVolMeshCastsShadow(h.pos-paths[id].rayDir*0.1f,paths[id].rayDir,0.2f)?0x80000000u:0u);
        uint crossings=paths[id].volCrossings;
        if(crossings<8u && wfIter+1<gMaxBounces+10 && paths[id].bounce<gMaxBounces){
            paths[id].volCrossings=crossings+1;
            paths[id].rayOrig=h.pos+paths[id].rayDir*(h.frontFace?1e-3f:1e-4f);
            enqueue(1-q,id);
        }
        return;
    }
    hits[id]=h;
    // Before Shade, reuse slot zero for visibility along a BSDF ray
    // that hit a non-shadow caster. Light repopulates the slots later.
    if(h.valid==2u && gSkyIntensity>0 && (gSkyCameraVis&2u)!=0u &&
            paths[id].prevBsdfPdf>=0 && !paths[id].inMedium){
        ShadowWork probe=(ShadowWork)0;
        probe.direction=paths[id].rayDir;
        probe.distance=1e15f;
        probe.density=-1.0f; // trace from the previous vertex
        probe.diffuse=float3(1,1,1);
        shadows[id]=probe;
        enqueue(6,id);
    }
    bool medium=inside || paths[id].inMedium ||
        (gVolFogMode!=0 && !paths[id].didAtmoVol && paths[id].bounce==0);
    if(medium)enqueue(3,id);
    else enqueue(4,id);
}
[numthreads(64,1,1)]
void Volume(uint i:SV_DispatchThreadID) {
    uint q=3;
    if(i>=queues[q])return;
    uint id=queues[queueBase(q)+i];
    uint3 tid=uint3(pixelOf(id),0);
    SurfaceHit hit=hits[id];
    State state=paths[id];
@common@
@load@
    bool lit=false;
    uint pathIter;
    for(pathIter=wfIter;pathIter<=wfIter;++pathIter){
@volume@
        lit=true;
        break;
    }
@save@
    if(lit) enqueue(4,id);
    else if(pathIter>wfIter) resumePath(state,id);
@store_volume@
}
[numthreads(64,1,1)]
void Shade(uint i:SV_DispatchThreadID) {
    uint q=4;
    if(i>=queues[q])return;
    uint id=queues[queueBase(q)+i];
    uint3 tid=uint3(pixelOf(id),0);
    SurfaceHit hit=hits[id];
    State state=paths[id];
    bool primary=state.bounce==0;
    bool guides=primary || state.passGuideThrough;
@common@
@load@
    bool lit=false;
    uint pathIter;
    for(pathIter=wfIter;pathIter<=wfIter;++pathIter){
@shade@
        MaterialWork work;
        work.em=em;
        work.effClamp=effClamp;
        surfaces[id]=work;
        // Shade reads SurfaceHit by value. Keep the original intersection for Light.
        lit=true;
        break;
    }
@save@
    if(lit) enqueue(2,id);
    else if(pathIter>wfIter) resumePath(state,id);
@store_shade@
}
[numthreads(64,1,1)]
void Light(uint i:SV_DispatchThreadID) {
    if(i>=queues[2])return;
    uint id=queues[queueBase(2)+i];
    uint3 tid=uint3(pixelOf(id),0);
    SurfaceHit hit=hits[id];
    State state=paths[id];
    EvalMat em=surfaces[id].em;
    float effClamp=surfaces[id].effClamp;
@common@
@load@
    wfUseDI=(wfMode&1) && wfIter==0;
    wfPixel=tid.xy;
    wfMotion=firstMotionVec;
    shadowPixel=id;
    shadowCount=0;
@light@
    paths[id].rng=rng;
    paths[id].analyticCount=analyticCount;
    paths[id].shadowTotal=shadowCount;
}
[numthreads(64,1,1)]
void Shadow(uint3 tid:SV_DispatchThreadID) {
    uint i=tid.x+tid.y*(65535u*64u);
    if(i>=queues[6])return;
    uint slot=queues[queueBase(6)+i];
    uint id=slot%(gWidth*gHeight);
    ShadowWork work=shadows[slot];
    float3 orig=hits[id].pos+hits[id].geomN*2e-3f;
    if(work.density<0){
        orig=paths[id].rayOrig;
        work.density=1;
    }
    float3 vis=traceShadowTransmittanceRGB(orig,work.direction,work.distance,paths[id].inVolMesh,paths[id].volMeshMatId);
    vis=lerp(float3(1,1,1),vis,work.density);
    shadows[slot].diffuse=work.diffuse*vis;
    shadows[slot].specular=work.specular*vis;
}
[numthreads(64,1,1)]
void Scatter(uint i:SV_DispatchThreadID) {
    if(i>=queues[2])return;
    uint id=queues[queueBase(2)+i];
    uint3 tid=uint3(pixelOf(id),0);
    SurfaceHit hit=hits[id];
    State state=paths[id];
    EvalMat em=surfaces[id].em;
    float effClamp=surfaces[id].effClamp;
@common@
@load@
    wfPixel=tid.xy;
    float3 V=-rayDir;
    float3 N=dot(hit.shadN,V)<0 ? hit.geomN:hit.shadN;
    float3 directD=0,directS=0;
    [loop] for(uint j=0;j<state.analyticCount;++j){
        ShadowWork w=shadows[shadowSlot(id,j)];
        directD+=w.diffuse;
        directS+=w.specular;
    }
    uint pathIter;
    for(pathIter=wfIter;pathIter<=wfIter;++pathIter){
@scatter@
    }
@save@
    if(pathIter>wfIter)resumePath(state,id);
@store_scatter@
}
[numthreads(64,1,1)]
void Subsurface(uint i:SV_DispatchThreadID) {
    if(i>=queues[5])return;
    uint id=queues[queueBase(5)+i];
    uint3 tid=uint3(pixelOf(id),0);
    SurfaceHit hit=hits[id];
    State state=paths[id];
    EvalMat em=surfaces[id].em;
    float effClamp=surfaces[id].effClamp;
@common@
@load@
    float3 nextDir=rayDir;
    float3 N=hit.shadN;
    uint pathIter;
    for(pathIter=wfIter;pathIter<=wfIter;++pathIter){
@sss@
    }
@save@
    if(pathIter>wfIter)resumePath(state,id);
@store_sss@
}
[numthreads(8,8,1)]
void Resolve(uint3 tid:SV_DispatchThreadID) {
    if(tid.x>=gWidth||tid.y>=gHeight)return;
    State state=paths[tid.y*gWidth+tid.x];
@common@
@load@
@finish@

// Stable partition of a compact queue using the existing hit records.
// All 256 inputs stay in registers until every lane has read its ID.
// Colliding keys only affect coherence, never the material used by Shade.
groupshared uint groupMask[32*8];
groupshared uint bucketSize[32];
groupshared uint bucketBase[32];
[numthreads(256,1,1)]
void GroupPaths(uint3 group:SV_GroupID,uint lane:SV_GroupIndex) {
    uint q=wfIter; // 3 volume, 4 surfaces
    uint start=group.x*256;
    uint count=queues[q];
    if(start>=count) return;
    uint base=queueBase(q)+start;
    groupMask[lane]=0;
    GroupMemoryBarrierWithGroupSync();
    uint id=0, key=0;
    bool live=start+lane<count;
    if(live){
        id=queues[base+lane];
        if(q==4) {
            key=hits[id].valid ? (hits[id].matId%31u):31;
        }else{
            key=paths[id].inVolMesh ? 2u+(paths[id].volMeshMatId&0xFFFFu)%30u :
                (paths[id].inMedium ? 1u:0u);
        }
        InterlockedOr(groupMask[key*8+lane/32],1u<<(lane%32));
    }
    AllMemoryBarrierWithGroupSync();
    if(lane<32){
        uint n=0;
        [unroll] for(uint k=0;k<8;k++) n+=countbits(groupMask[lane*8+k]);
        bucketSize[lane]=n;
    }
    GroupMemoryBarrierWithGroupSync();
    if(lane<32){
        uint offset=0;
        [unroll] for(uint k=0;k<32;k++) if(k<lane)offset+=bucketSize[k];
        bucketBase[lane]=offset;
    }
    GroupMemoryBarrierWithGroupSync();
    if(live){
        uint dst=bucketBase[key];
        [unroll] for(uint k=0;k<8;k++){
            uint bits=groupMask[key*8+k];
            if(k==lane/32)bits&=(1u<<(lane%32))-1;
            if(k<=lane/32)dst+=countbits(bits);
        }
        queues[base+dst]=id;
    }
}
