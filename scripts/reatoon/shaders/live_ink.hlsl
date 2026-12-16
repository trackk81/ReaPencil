#include "line_kernel.ogsfh"
// A single visibility query per output pixel, independent of the path tracer's
// jitter, sample count and temporal upscaler. Coordinates match the line pass.
cbuffer Frame : register(b0) {
    float4x4 invVP;
    float3 eye; float farPlane;
    uint width,height,stage,options;
    float4 projectX,projectY,projectW;
    uint fixedCount,movingCount,offset;
    float reproject;
};
RaytracingAccelerationStructure scene : register(t0);
StructuredBuffer<uint> firstTri : register(t1);
StructuredBuffer<uint> materials : register(t2);
StructuredBuffer<uint> indices : register(t3);
ByteAddressBuffer vertices : register(t4);
struct Style { float3 rgb; float width; float cosine; float opacity; uint mask; float cosineMax; };
StructuredBuffer<Style> styles : register(t5);
RWStructuredBuffer<uint4> hits : register(u0);
RWByteAddressBuffer lines : register(u1);

RWStructuredBuffer<uint> edges : register(u2);
#define SAMPLES (options>>8)
#define PITCH (width*SAMPLES)
float3 vertex(uint i) { return asfloat(vertices.Load3(28*indices[i])); }
uint packNormal(float3 n) {
    uint3 v=uint3(saturate(n*.5+.5)*511+.5);
    return v.x|(v.y<<9)|(v.z<<18);
}
float3 normal(uint v){return float3(v&511,(v>>9)&511,(v>>18)&511)*(2./511.)-1.;}
uint4 traceSurface(uint2 p) {
    float2 uv=(float2(p)+.5)/(float2(width,height)*SAMPLES);
    float2 ndc=float2(uv.x*2-1,1-uv.y*2);
    float4 nearPoint=mul(invVP,float4(ndc,-1,1));
    float3 d=nearPoint.xyz/nearPoint.w;
    RayDesc ray;
    ray.Origin=eye+d; ray.Direction=normalize(d); ray.TMin=0; ray.TMax=farPlane*2;
    RayQuery<RAY_FLAG_FORCE_OPAQUE | RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> q;
    q.TraceRayInline(scene,RAY_FLAG_NONE,1,ray);
    while(q.Proceed()){}
    if(q.CommittedStatus()!=COMMITTED_TRIANGLE_HIT)return uint4(0,0,0,0);
    uint inst=q.CommittedInstanceID();
    uint tri=firstTri[inst]+q.CommittedPrimitiveIndex();
    float3 a=vertex(3*tri);
    float3 b=vertex(3*tri+1),c=vertex(3*tri+2);
    float3 n=cross(b-a,c-a);
    n=normalize(mul(n,(float3x3)q.CommittedWorldToObject3x4()));
    uint info=materials[tri];
    uint overrideId=q.CommittedInstanceContributionToHitGroupIndex();
    if(overrideId)info=(info&0xffff0000)|(overrideId-1);
    uint incidence=uint(saturate(abs(dot(ray.Direction,n)))*127+.5);
    return uint4(asuint(q.CommittedRayT()+length(d)),info,packNormal(n),inst|(incidence<<24));
}
uint styleIndex(uint info){
    uint obj=info>>16;
    return styles[obj].mask?obj:65536+(info&65535);
}
uint edge(uint4 a,uint4 b,uint axis){
    if(!a.x&&!b.x)return 0;
    bool front=a.x&&(!b.x||a.x<=b.x);
    uint4 f=front?a:b;
    uint4 back=front?b:a;
    uint slot=styleIndex(f.y);
    Style s=styles[slot];
    if(!s.mask||s.width<=0)return 0;
    bool boundary=!back.x || ((f.w^back.w)&0xffffff) || ((f.y^back.y)>>16);
    float gap=abs(asfloat(f.x)-asfloat(back.x));
    float incidence=((f.w>>24)&127)/127.;
    bool stepDepth=gap*max(.001,incidence)>asfloat(f.x)*(.005/SAMPLES);
    bool draw=((s.mask&1)&&(!back.x||stepDepth||boundary)) ||
              ((s.mask&2)&&back.x&&((f.y^back.y)&65535)) ||
              ((s.mask&4)&&boundary&&back.x&&!stepDepth);
    if(!draw&&!boundary){
        float3 na=normal(a.z),nb=normal(b.z);
        float cosA=dot(normalize(na),normalize(nb));
        draw=(s.mask&8)&&cosA<s.cosine&&cosA>=s.cosineMax-.004;
    }
    return draw?slot+1:0;
}
// Each site identifies the half-sample boundary between two neighboring rays.
uint resolve(uint2 pixel){
    float best=0;
    float3 rgb=0;
    int r=int((options&255)+1)*int(SAMPLES);
    int2 origin=int2(pixel*SAMPLES);
    float2 center=float2(origin)+(SAMPLES-1)*.5;
    int2 lo=max(0,origin-r);
    int2 hi=min(int2(width,height)*int(SAMPLES)-1,origin+r);
    [loop] for(int j=lo.y;j<=hi.y;j++)
    [loop] for(int i=lo.x;i<=hi.x;i++){
        uint code=edges[j*PITCH+i];
        if(!code)continue;
        float2 delta=float2(i,j)-center;
        float2 offset=abs(delta+.5);
        float d2=1e8;
        if(code&1)d2=offset.x*offset.x+delta.y*delta.y;
        if(code&2)d2=min(d2,offset.y*offset.y+delta.x*delta.x);
        Style s=styles[code>>2];
        float dist=sqrt(d2)/SAMPLES;
        float weight=saturate(.5+(s.width*.5-dist)*.53)*min(1.,s.width);
        if(weight*s.opacity>best){best=weight*s.opacity;rgb=s.rgb;}
    }
    uint4 c=uint4(saturate(float4(rgb*best,best))*255+.5);
    return c.x|(c.y<<8)|(c.z<<16)|(c.w<<24);
}

// Precision mode consumes unoccluded and occluded candidate edges together.
// One worker owns a segment and joins contiguous visible samples before drawing.
struct Stroke {float4 xy; float3 a; float size; float3 b; uint color;};
ByteAddressBuffer strokes : register(t6);
float3 texel(uint start,uint3 shape,int2 p){
    int2 size=int2(shape.xy);
    if(shape.z) p=(p+size)%size;
    else p=clamp(p,0,size-1);
    return asfloat(strokes.Load3(start+16+12*(p.y*shape.x+p.x)));
}
// GPU vector strokes use the same compact parameter records as GL.
float3 rpReadBrush(uint source, int i) {
    return asfloat(strokes.Load3(source+16+(uint)i*12));
}
#define RP_LIVE_BRUSH
#define sampler2D uint
#define vec2 float2
#define vec3 float3
#define mix lerp
#define fract frac
#define atan atan2
#include "brush_direct.ogsfh"
#undef atan
#undef fract
#undef mix
#undef vec3
#undef vec2
#undef sampler2D
#undef RP_LIVE_BRUSH
float3 sampleBrush(uint slot,float t,float3 base){
    uint start=strokes.Load(slot+20);
    if(!start)return base;
    float4 ends=asfloat(strokes.Load4(slot));
    float2 uv=lerp(ends.xy,ends.zw,t);
    if(strokes.Load(start+12)==1u) return lerp(base,rpEvaluateBrush(start,uv),asfloat(strokes.Load(slot+16)));
    uint3 shape=strokes.Load3(start);
    float2 xy=(shape.z?frac(uv):saturate(uv))*shape.xy-.5;
    int2 q=int2(floor(xy));
    float2 f=frac(xy);
    float3 a=lerp(texel(start,shape,q),texel(start,shape,q+int2(1,0)),f.x);
    float3 b=lerp(texel(start,shape,q+int2(0,1)),texel(start,shape,q+1),f.x);
    return lerp(base,saturate(lerp(a,b,f.y)),asfloat(strokes.Load(slot+16)));
}
void capsule(float2 a,float2 b,float size,uint rgb,float opacity,uint mapped){
    float2 d=b-a;
    float radius=size+.5;
    int2 limit=int2(width,height)*2-1;
    int2 lo=max(0,int2(floor(min(a,b)-radius)));
    int2 hi=min(limit,int2(ceil(max(a,b)+radius)));
    float scale=rcp(max(dot(d,d),1e-12));
    for(int y=lo.y;y<=hi.y;y++){
        // Restrict work to the row intersected by the expanded segment.
        float2 span=float2(lo.x,hi.x);
        if(abs(d.y)>.001){
            float2 ends=a.x+clamp((y+.5-a.y+float2(-radius,radius))/d.y,0,1)*d.x;
            span=float2(max(span.x,floor(min(ends.x,ends.y)-radius)),
                        min(span.y,ceil(max(ends.x,ends.y)+radius)));
        }
        for(int x=int(span.x);x<=int(span.y);x++){
        float2 v=float2(x,y)+.5-a;
        float along=dot(v,d);
        if(((mapped&2)&&along<0)||((mapped&4)&&along>=dot(d,d)))continue;
        float alpha=opacity*rpCoverage(size,length(v-d*saturate(dot(d,v)*scale)));
        if(alpha<=0)continue;
        uint i=y*(width*2)+x;
        uint old=edges[i],prev;
        [allow_uav_condition] while((old>>24)<255){
            float4 prior=float4(old&255,(old>>8)&255,(old>>16)&255,old>>24);
            float4 ink=float4(rgb&255,(rgb>>8)&255,(rgb>>16)&255,255);
            if(mapped&&prior.a>=alpha*255)break;
            uint4 c=uint4((mapped?ink*alpha:lerp(prior,ink,alpha))+.5);
            uint value=c.x|(c.y<<8)|(c.z<<16)|(c.w<<24);
            InterlockedCompareExchange(edges[i],old,value,prev);
            if(prev==old)break;
            old=prev;
        }
        }
    }
}
void stroke(Stroke s,float opacity,uint binding,float2 uvRange,uint planeBase,float depthBias){
    bool unionBase=false;
    if(binding&&strokes.Load(binding+20)==0&&strokes.Load(binding+44)==0){
        unionBase=asfloat(strokes.Load(binding+16))<0||asfloat(strokes.Load(binding+40))<0;
        binding=0;
    }
    float2 a=s.xy.xy*2, d=s.xy.zw*2-a;
    float2 pad=s.size+2;
    float2 r=rcp(float2(abs(d.x)<1e-8?1e-8:d.x,abs(d.y)<1e-8?1e-8:d.y));
    float2 t0=(-pad-a)*r,t1=(float2(width,height)*2+pad-a)*r;
    float2 lo=min(t0,t1),hi=max(t0,t1);
    float start=max(0,max(lo.x,lo.y)),end=min(1,min(hi.x,hi.y));
    if(end<=start)return;
    int count=max(1,int(ceil(length(d)*(end-start)*(binding?1.:1.5))));
    float step=(end-start)/count;
    float3 forward=normalize(cross(mul(invVP,float4(1,0,0,0)).xyz,
                                   mul(invVP,float4(0,1,0,0)).xyz));
    float za=dot(s.a,forward),zb=dot(s.b,forward);
    int begin=-1;
    for(int k=0;k<count;k++){
        float t=start+(k+.5)*step;
        float3 v=lerp(s.a,s.b,t*za/lerp(zb,za,t));
        float dist=length(v);
        RayDesc ray;
        ray.Origin=eye;
        ray.Direction=v/dist;
        float4 nearPoint=mul(invVP,float4(0,0,-1,1));
        float nearDistance=abs(dot(forward,nearPoint.xyz)/nearPoint.w/dot(forward,ray.Direction));
        // World-space FP32 uncertainty grows with distance from the origin.
        // A smoothed DXR surface can also bulge above a long polygon chord.
        float precisionBias=max(dist*.00002,min(dist*.002,length(eye)*1.e-6));
        float chordBias=min(dist*.022,.28*dot(s.b-s.a,s.b-s.a)/dist);
        ray.TMin=min(dist*.99,nearDistance);
        ray.TMax=max(ray.TMin,dist-(planeBase?max(dist,length(eye))*1.e-6:(binding?max(precisionBias,dist*.0005):precisionBias)+chordBias));
        RayQuery<RAY_FLAG_FORCE_OPAQUE|RAY_FLAG_ACCEPT_FIRST_HIT_AND_END_SEARCH|RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> q;
        q.TraceRayInline(scene,RAY_FLAG_NONE,1,ray);
        while(q.Proceed()){}
        bool visible=q.CommittedStatus()==COMMITTED_NOTHING;
        if(planeBase){
            uint lookup=strokes.Load(planeBase+12);
            if(lookup){
                uint cols=strokes.Load(planeBase+28),ss=strokes.Load(planeBase+44);
                float2 xy=(a+t*d)*(.5*ss);
                uint2 pixel=uint2(clamp(xy,0,float2(width,height)*ss-1));
                uint tile=strokes.Load(lookup+4*((pixel.y/16)*cols+pixel.x/16));
                if(tile){
                    float3 plane=asfloat(strokes.Load3(tile+12*((pixel.y%16)*16+pixel.x%16)));
                    float invZ=dot(plane,float3(xy,1));
                    float z=abs(dot(v,asfloat(strokes.Load3(planeBase+32))));
                    float delta=z*invZ-1;
                    if(delta<=2.e-7)visible=true;
                    else if(delta>depthBias*max(1.,z)*invZ)visible=false;
                }
            }
        }
        if(binding){
            if(visible){
                float u=lerp(uvRange.x,uvRange.y,t*za/lerp(zb,za,t));
                float3 rgb=float3(s.color&255,(s.color>>8)&255,(s.color>>16)&255)/255.;
                uint3 color=uint3(sampleBrush(binding+24,u,rgb)*255+.5);
                float size=s.size*dot(sampleBrush(binding,u,1.),float3(1,1,1)/3.);
                if(size>0) capsule(a+(start+k*step)*d,a+(start+(k+1)*step)*d,size,
                    color.x|(color.y<<8)|(color.z<<16),opacity,1|(k>0?2:0)|(k+1<count?4:0));
            }
            continue;
        }
        if(visible&&begin<0)begin=k;
        if(begin>=0&&(!visible||k==count-1)){
            float2 p=a+(start+begin*step)*d;
            float2 v1=a+(start+(k+(visible?1:0))*step)*d;
            capsule(p,v1,s.size,s.color,opacity,unionBase?1:0);
            begin=-1;
        }
    }
}
// Stroke parameters are per candidate, so independent feature brushes can
// share a dispatch. The optional map binding stays on the original surface.
float inkNoise(uint2 table,uint row,float x){
    uint i=uint(floor(x))%(table.y-1);
    float2 h=asfloat(strokes.Load2(table.x+4*(row*table.y+i)));
    float f=frac(x);
    return lerp(h.x,h.y,f*f*(3-2*f));
}
float2 inkOffset(float d,uint pattern,float period,float amp){
    float f=frac(d/period);
    if(pattern==2)return float2(0,amp*(1-4*abs(f-.5)));
    if(pattern==3)return float2(0,amp*sin(6.283185307*d/period));
    if(pattern==4)return float2(0,-amp*sin(3.141592654*f));
    if(pattern==5)return float2(-period*.55*(f-.5),amp*(2*f-1));
    if(pattern==6)return float2(period*.34*sin(6.283185307*f),amp*(1-cos(6.283185307*f)));
    return 0;
}
void presetStroke(Stroke s,float opacity,uint binding,uint base,uint id){
    uint p=base+48+48*id;
    float4 phase=asfloat(strokes.Load4(p));
    uint pattern=uint(phase.z),tex=uint(phase.w);
    if(!pattern&&!tex){stroke(s,opacity,binding,float2(0,1),0,0);return;}
    float4 settings=asfloat(strokes.Load4(p+16));
    float period=settings.x,amp=settings.y;
    float2 d=s.xy.zw-s.xy.xy;
    float len=length(d);
    if(len<1.e-8)return;
    float2 tangent=d/len*(phase.y<phase.x?-1:1);
    float2 normal=float2(-tangent.y,tangent.x);
    float pad=period+amp+s.size;
    float2 inv=rcp(float2(abs(d.x)<1.e-8?1.e-8:d.x,abs(d.y)<1.e-8?1.e-8:d.y));
    float2 a=(-pad-s.xy.xy)*inv,b=(float2(width,height)+pad-s.xy.xy)*inv;
    float2 lo=min(a,b),hi=max(a,b);
    float start=max(0,max(lo.x,lo.y)),end=min(1,min(hi.x,hi.y));
    if(end<=start)return;
    uint count=max(1u,uint(ceil(len*(end-start)/(tex?1.:min(1.,period/24.)))));
    uint lanes=rpLanes(tex);
    float span=rpWidth(tex,s.size)*asfloat(strokes.Load(p+32));
    float threshold=rpCutoff(tex,settings.w);
    uint2 table=strokes.Load2(p+36);
    float3 right=asfloat(strokes.Load3(base)),down=asfloat(strokes.Load3(base+16));
    float3 fw=asfloat(strokes.Load3(base+32));
    if(strokes.Load(0)==0x42525632){
        fw=normalize(projectW.xyz);
        float3 rx=projectX.xyz-fw*dot(projectX.xyz,fw);
        float3 ry=projectY.xyz-fw*dot(projectY.xyz,fw);
        right=rx*(2./(width*dot(rx,rx)));
        down=ry*(-2./(height*dot(ry,ry)));
    }
    float za=dot(fw,s.a),zb=dot(fw,s.b);
    [loop]for(uint j=0;j<count;++j){
        float2 t=lerp(start,end,float2(j,j+1)/count);
        float2 dist=max(0.,lerp(phase.x,phase.y,t));
        float mid=(dist.x+dist.y)*.5;
        if(pattern==1&&frac(mid/period)>=.6)continue;
        if(pattern==5&&abs(frac(dist.x/period)-frac(dist.y/period))>=.5)continue;
        float2 u=t*za/lerp(zb,za,t);
        float2 z=lerp(za,zb,u);
        [loop]for(uint lane=0;lane<lanes;++lane){
            if(tex&&inkNoise(table,2+lanes+lane,mid*.9)<=threshold)continue;
            Stroke child=s;
            if(tex)child.size=span*1.12/lanes;
            [unroll]for(uint k=0;k<2;++k){
                float x=dist[k];
                float2 shift=inkOffset(x,pattern,period,amp);
                if(tex){
                    shift.y+=rpOffset(lane,lanes,span,settings.z,inkNoise(table,0,x*.055),
                                      inkNoise(table,2+lane,x*.65),inkNoise(table,1,x*.12));
                }
                float2 delta=tangent*shift.x+normal*shift.y;
                float2 xy=s.xy.xy+t[k]*d+delta;
                float3 v=lerp(s.a,s.b,u[k])+z[k]*(right*delta.x+down*delta.y);
                if(k==0){child.xy.xy=xy;child.a=v;}
                else{child.xy.zw=xy;child.b=v;}
            }
            stroke(child,opacity,binding,u,(tex!=0||pattern>1)?base:0,asfloat(strokes.Load(p+44)));
        }
    }
}
uint filtered(int2 p){
    float4 total=0;
    [unroll]for(int y=-1;y<=1;y++)
    [unroll]for(int x=-1;x<=1;x++){
        int2 pos=clamp(p+int2(x,y),0,int2(width,height)-1)*2;
        float weight=rpWeight(x)*rpWeight(y)*.25;
        [unroll]for(uint j=0;j<4;j++){
            uint c=edges[(pos.y+(j>>1))*width*2+pos.x+(j&1)];
            total+=float4(c&255,(c>>8)&255,(c>>16)&255,c>>24)*weight;
        }
    }
    uint4 c=uint4(total+.5);
    return c.x|(c.y<<8)|(c.z<<16)|(c.w<<24);
}
struct HardEdge {float3 a;uint info;float3 b;uint second;};
StructuredBuffer<HardEdge> fixedHard:register(t7);
StructuredBuffer<HardEdge> movingHard:register(t8);
float2 pixelAt(float3 pointWorld) {
    float4 p=float4(pointWorld,1);
    float2 uv=float2(dot(projectX,p),-dot(projectY,p))/dot(projectW,p);
    return (uv*.5+.5)*float2(width,height);
}
void cageLine(uint index){
    HardEdge e;
    if(index<fixedCount)e=fixedHard[index];
    else e=movingHard[index-fixedCount];
    Style s=styles[styleIndex(e.info)];
    if(!(s.mask&16))s=styles[styleIndex(e.second)];
    if(!(s.mask&16)||s.width<=0||s.opacity<=0)return;
    float za=dot(projectW,float4(e.a,1)),zb=dot(projectW,float4(e.b,1));
    float4 nearPt=mul(invVP,float4(0,0,-1,1));
    float znear=abs(rcp(nearPt.w));
    if(max(za,zb)<=znear||min(za,zb)>=farPlane)return;
    float3 a=e.a,b=e.b;
    if(za<znear||za>farPlane)a=lerp(e.a,e.b,(clamp(za,znear,farPlane)-za)/(zb-za));
    if(zb<znear||zb>farPlane)b=lerp(e.b,e.a,(clamp(zb,znear,farPlane)-zb)/(za-zb));
    Stroke st;
    st.xy=float4(pixelAt(a),pixelAt(b));
    st.a=a-eye;st.b=b-eye;st.size=s.width;
    uint3 rgb=uint3(saturate(s.rgb)*255+.5);
    st.color=rgb.x|(rgb.y<<8)|(rgb.z<<16);
    stroke(st,saturate(s.opacity),0,float2(0,1),0,0);
}
// Resident packets store two octahedral face normals instead of screen endpoints.
float3 decodeFace(float2 p){
    float3 n=float3(p,1-abs(p.x)-abs(p.y));
    n.xy+=float2(n.x<0?1:-1,n.y<0?1:-1)*max(0,-n.z);
    return n;
}
[numthreads(8,8,1)]
void main(uint3 tid:SV_DispatchThreadID){
    if(stage==3){if(tid.x<width*2&&tid.y<height*2)edges[tid.y*width*2+tid.x]=0;return;}
    if(stage==4){
        uint i=tid.x*8+tid.y;
        if(i>=options)return;
        bool world=strokes.Load(0)==0x42525632;
        bool mapped=world||strokes.Load(0)==0x42525631;
        uint at=i*48+(mapped?16:0);
        Stroke s;
        s.xy=asfloat(strokes.Load4(at));
        s.a=asfloat(strokes.Load3(at+16));
        s.size=asfloat(strokes.Load(at+28));
        s.b=asfloat(strokes.Load3(at+32));
        s.color=strokes.Load(at+44);
        if(world){
            float3 a=s.a,b=s.b;
            if(s.xy.x>=20){
                // Editable endpoints are offsets in the shared world point array.
                uint3 ia=asuint(a),ib=asuint(b);
                a=asfloat(strokes.Load3(ia.x));
                b=asfloat(strokes.Load3(ib.x));
                if(s.xy.x<28){
                    float3 v=cross(eye-a,b-a);
                    bool frontA=(dot(v,asfloat(strokes.Load3(ia.y))-a)>0)!=(ia.z!=0);
                    bool frontB=(dot(v,asfloat(strokes.Load3(ib.y))-a)>0)!=(ib.z!=0);
                    if((frontA!=frontB)==(s.xy.x>22))return;
                }
            }else if(s.xy.x<8){
                bool interior=s.xy.x>2;
                if(interior)s.xy.x-=4;
                float3 v=eye-a;
                bool outline=(dot(decodeFace(s.xy.xy),v)>0)!=(dot(decodeFace(s.xy.zw),v)>0);
                if(outline==interior)return;
            }
            float za=dot(projectW,float4(a,1)),zb=dot(projectW,float4(b,1));
            float znear=abs(rcp(mul(invVP,float4(0,0,-1,1)).w));
            if(max(za,zb)<=znear||min(za,zb)>=farPlane)return;
            float3 origA=a,origB=b;
            if(za<znear||za>farPlane)a=lerp(origA,origB,(clamp(za,znear,farPlane)-za)/(zb-za));
            if(zb<znear||zb>farPlane)b=lerp(origB,origA,(clamp(zb,znear,farPlane)-zb)/(za-zb));
            s.xy=float4(pixelAt(a),pixelAt(b));
            s.a=a-eye;s.b=b-eye;
        }else if(reproject>0){
            float3 origin=asfloat(uint3(fixedCount,movingCount,offset));
            float3 a=s.a+origin,b=s.b+origin;
            if(dot(projectW,float4(a,1))<=.0001||dot(projectW,float4(b,1))<=.0001)return;
            s.xy=float4(pixelAt(a),pixelAt(b));
            s.a=a-eye;s.b=b-eye;
        }
        uint binding=mapped?at+options*48:0;
        uint presets=mapped?strokes.Load(12):0;
        float opacity=1.-(s.color>>24)/255.;
        if(presets)presetStroke(s,opacity,binding,presets,i);
        else stroke(s,opacity,binding,float2(0,1),0,0);
        return;
    }
    if(stage==6){uint i=offset+tid.x*8+tid.y;if(i<fixedCount+movingCount)cageLine(i);return;}
    if(stage==7){
        if(tid.x>=width||tid.y>=height)return;
        uint addr=(tid.y*width+tid.x)*4;
        uint hard=filtered(tid.xy);
        if((hard>>24)>(lines.Load(addr)>>24))lines.Store(addr,hard);
        return;
    }
    if(stage==5){if(tid.x<width&&tid.y<height)lines.Store((tid.y*width+tid.x)*4,filtered(tid.xy));return;}
    if(stage==2){
        if(tid.x<width&&tid.y<height)lines.Store((tid.y*width+tid.x)*4,resolve(tid.xy));
        return;
    }
    if(tid.x>=PITCH||tid.y>=height*SAMPLES)return;
    uint idx=tid.y*PITCH+tid.x;
    if(stage==0){hits[idx]=traceSurface(tid.xy);return;}
    uint4 a=hits[idx];
    uint x=tid.x+1<PITCH?edge(a,hits[idx+1],1):0;
    uint y=tid.y+1<height*SAMPLES?edge(a,hits[idx+PITCH],2):0;
    uint slot=x?x:y;
    edges[idx]=slot?((slot-1)<<2)|(x?1:0)|(y?2:0):0;
}
