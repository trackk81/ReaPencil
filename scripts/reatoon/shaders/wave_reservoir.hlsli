cbuffer WaveCB : register(b1) {
    uint wfIter, wfMode, wfBank, wfValid;
};
struct History {
    float3 p; uint obj;
    float3 n; uint lightId;
    float weight; float count;
    float3 giP; uint giObj;
    float3 giN; float giCount;
    float3 y; float giWeight;
    float3 yn; float giAge;
    float3 radiance; float age;
};
RWStructuredBuffer<History> history : register(u16);
static bool wfUseDI=false;
static bool wfMergedDI=false;
static uint2 wfPixel=0;
static float2 wfMotion=0;
// Read exclusively from the previous bank. Reproject to pixel coordinates,
// then test the center and a rotating neighbor against the receiving surface.
bool previousSample(uint2 xy,float2 motion,uint k,inout uint seed,out History h) {
    h=(History)0;
    if(!wfValid || !all(isfinite(motion)))return false;
    int2 at=int2(round(float2(xy)+motion));
    if(k)at+=int2(round(4*rand2(seed)-2));
    if(any(at<0)||any(at>=int2(gWidth,gHeight)))return false;
    h=history[(1-wfBank)*gWidth*gHeight+at.y*gWidth+at.x];
    return true;
}
bool compatible(float3 p,float3 n,float3 q,float3 m) {
    float tolerance=max(0.004,length(p-gCamPos)*0.006);
    return dot(n,m)>0.96 && length(q-p)<tolerance && abs(dot(q-p,n))<tolerance*0.2;
}


// Pair active lanes from the same screen tile. Compaction may regroup
// unrelated paths, so validate both screen and surface distance later.
// Never read an inactive lane in divergent BSDF/light branches.
uint spatialLane(){
    uint lane=WaveGetLaneIndex();
    uint other=lane^1u;
    uint4 active=WaveActiveBallot(true);
    if((active[other/32u] & (1u<<(other%32u)))==0u)other=lane;
    uint2 xy=WaveReadLaneAt(wfPixel,other);
    return all(abs(int2(xy)-int2(wfPixel))<=8) ? other:lane;
}

// ReSTIR DI over discrete light identities. The four deterministic lights
// remain outside the reservoir. Area UV and visibility are evaluated anew.
void reuseDI(inout uint winner,inout float scale,float3 p,float3 n,uint obj,uint top[4]) {
    uint id=wfPixel.y*gWidth+wfPixel.x;
    uint seed=pcgHash(id^gTemporalSeed^0x55cb1829);
    float target=evalLightImportanceW(gLights[winner],p,n,true);
    float sum=scale*target, count=1, age=0;
    uint other=spatialLane();
    History local=(History)0;
    local.p=WaveReadLaneAt(p,other);
    local.n=WaveReadLaneAt(n,other);
    local.obj=WaveReadLaneAt(obj,other);
    local.lightId=WaveReadLaneAt(winner,other);
    local.weight=WaveReadLaneAt(scale,other);
    local.count=other==WaveGetLaneIndex()?0:1;
    [loop] for(uint k=0;k<3;++k){
        History h=local;
        if(k>0){
            if(!previousSample(wfPixel,wfMotion,k-1,seed,h))continue;
        }
        uint li=h.lightId;
        if(h.count<=0 || h.age>=5 || li>=gLightCount || obj!=h.obj || !compatible(p,n,h.p,h.n))continue;
        if(li==top[0]||li==top[1]||li==top[2]||li==top[3]||!isLightLinked(obj,li))continue;
        float t=evalLightImportanceW(gLights[li],p,n,true);
        float m=min(h.count,3.0);
        float w=t*h.weight*m;
        if(t<=1e-8 || !isfinite(w) || w<=0)continue;
        sum+=w;
        count+=m;
        if(rand01(seed)*sum<w){winner=li;target=t;age=k==0?0:h.age+1;}
    }
    wfMergedDI=count>1;
    scale=sum/max(target*count,1e-12);
    uint dst=wfBank*gWidth*gHeight+id;
    history[dst].p=p; history[dst].obj=obj;
    history[dst].n=n; history[dst].lightId=winner;
    history[dst].weight=scale; history[dst].count=count;
    history[dst].age=age;
}

// ReSTIR GI for one diffuse segment. Reconnect the secondary diffuse exit
// radiance, using the solid-angle Jacobian for shifted cosine proposals.
// Keep emissive hits, specular paths, sky, volumes and SSS on their own estimators.
float3 reuseGI(uint id,float3 p,float3 n,uint obj,float2 mv,SurfaceHit h,float3 L){
    uint seed=pcgHash(id^gTemporalSeed^0x7b15f3a9);
    float3 y=h.pos, yn=h.geomN, selected=L;
    float target=luminance(L), sum=target, count=1, age=0;
    if(target<1e-7 || !isfinite(target))return L;
    uint other=spatialLane();
    History local=(History)0;
    local.giP=WaveReadLaneAt(p,other);
    local.giN=WaveReadLaneAt(n,other);
    local.giObj=WaveReadLaneAt(obj,other);
    local.y=WaveReadLaneAt(y,other);
    local.yn=WaveReadLaneAt(yn,other);
    local.radiance=WaveReadLaneAt(L,other);
    local.giWeight=1;
    local.giCount=other==WaveGetLaneIndex()?0:1;
    [loop] for(uint k=0;k<3;++k){
        History r=local;
        if(k>0){
            if((wfValid&2u)==0 || !previousSample(wfPixel,mv,k-1,seed,r))continue;
        }
        if(r.giCount<1 || r.giAge>=3 || obj!=r.giObj || !compatible(p,n,r.giP,r.giN))continue;
        float3 a=r.y-r.giP,b=r.y-p;
        float a2=dot(a,a),b2=dot(b,b);
        if(min(a2,b2)<0.0001)continue;
        a*=rsqrt(a2);b*=rsqrt(b2);
        float src=dot(a,r.giN)*dot(-a,r.yn);
        float dst=dot(b,n)*dot(-b,r.yn);
        if(src<1e-4||dot(b,n)<=0||dot(-b,r.yn)<=0||dot(a,b)<0.98)continue;
        float J=dst*a2/(src*b2);
        if(J<0.5 || J>2)continue;
        float3 vis=traceShadowTransmittanceRGB(p+n*0.002,b,sqrt(b2)-0.005);
        float3 sampleL=r.radiance*vis;
        float t=luminance(sampleL);
        float m=min(r.giCount,2.0);
        float w=t*r.giWeight*J*m;
        if(!isfinite(w)||w<1e-7 || w>sum*8)continue;
        sum+=w;count+=m;
        if(rand01(seed)*sum<w){
            selected=sampleL;target=t;y=r.y;yn=r.yn;age=k==0?0:r.giAge+1;
        }
    }
    float W=sum/(target*count);
    uint dest=wfBank*gWidth*gHeight+id;
    history[dest].giP=p;history[dest].giN=n;history[dest].giObj=obj;
    history[dest].y=y;history[dest].yn=yn;history[dest].radiance=selected;
    history[dest].giWeight=W;history[dest].giCount=count;history[dest].giAge=age;
    return selected*W;
}
