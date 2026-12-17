// Op 32 stores a sampled-at-hit UV instruction. Op 33 carries raw parameters
// or control points, never precomputed texels. Both shadow and hit code use it.
float3 applyMayaBlend(float3 baseCol, float3 topCol, float alpha, uint mode);

// Four live operands suffice for two textured layers and a binary mask.
// The compiler checks the high-water mark before emitting a push.
struct RPGraphStack {
    float4 top, second, third, fourth;
};

void rpPush(inout RPGraphStack s, float4 v) {
    s.fourth = s.third;
    s.third = s.second;
    s.second = s.top;
    s.top = v;
}

float4 rpPop(inout RPGraphStack s) {
    float4 result = s.top;
    s.top = s.second;
    s.second = s.third;
    s.third = s.fourth;
    s.fourth = 0;
    return result;
}

// A connected knot indexes a child expression evaluated at this very hit.
// The slot travels with its authored position even when keys are reordered.
float4 rpKnot(uint index, RPGraphStack s) {
    RtxWorldProjLayer knot = gProjLayers[index];
    float4 p = projParamVec(knot.worldToProjUv, 0u);
#if !defined(RP_COMPACT)
    uint slot = knot.flags & 7u;
    if (slot) p.yzw = slot == 1 ? s.top.rgb : slot == 2 ? s.second.rgb :
                      slot == 3 ? s.third.rgb : s.fourth.rgb;
#endif
    return p;
}

float3 rpCurve(uint start, uint count, float t, bool maya, RPGraphStack s) {
    if (!count) return t.xxx;
    float4 firstKnot = rpKnot(start,s);
    if (t <= firstKnot.x) return firstKnot.yzw;
    uint lo = 0, hi = count;
    [loop] while (hi > lo + 1u) {
        uint mid = (lo + hi) / 2u;
        if (t < projParamVec(gProjLayers[start + mid].worldToProjUv, 0u).x) hi = mid;
        else lo = mid;
    }
    float4 p = rpKnot(start+lo,s);
    uint mode = (uint)gProjLayers[start+lo].alpha;
    if (hi == count || mode == 0u) return p.yzw;
    float4 q = rpKnot(start+hi,s);
    float u = saturate((t - p.x) / max(q.x - p.x, 1.e-8));
    if (maya) {
        if (mode == 2u) u *= u;
        if (mode == 3u) u *= 2-u;
        if (mode == 4u) u = .5-.5*cos(PI*u);
        if (mode == 5u || mode == 6u) {
            bool rising = dot(q.yzw-p.yzw,1.0.xxx)>0;
            u = (rising==(mode==5u)) ? sin(.5*PI*u) : 1-cos(.5*PI*u);
        }
    } else {
        if (mode == 2u) u = smoothstep(0., 1., u);
        if (mode == 3u) {
            float3 x = rpKnot(start + (lo ? lo-1 : 0),s).yzw;
            float3 y = rpKnot(start + min(hi+1,count-1),s).yzw;
            float3 a = p.yzw, b = q.yzw;
            return .5*(2*a + u*((b-x) + u*((2*x-5*a+4*b-y) + u*(-x+3*a-3*b+y))));
        }
    }
    return lerp(p.yzw, q.yzw, u);
}

float2 rpRotateUv(float2 uv, float2 cs) {
    uv -= .5;
    return float2(uv.x*cs.x-uv.y*cs.y, uv.x*cs.y+uv.y*cs.x)+.5;
}

float2 rpWrapUv(float2 uv) {
    return select(uv == 1., .9999.xx, frac(uv));
}

float2 rpPlaceUv(float2 uv, float4x4 m, out bool outside) {
    float4 a = projParamVec(m,0u), b = projParamVec(m,1u), c = projParamVec(m,2u), d = projParamVec(m,3u);
    uint f = (uint)d.x;
    float2 q = rpRotateUv(uv, b.xy) - c.xy;
    if (any(d.yz)) q += d.yz*float2(gradNoise2D(q*8),gradNoise2D(q*8+17.));
    outside = (!(f&1) && (q.x<0 || q.x>1)) || (!(f&2) && (q.y<0 || q.y>1));
    q = rpWrapUv(q);
    outside = outside || any(q > c.zw);
    q = q/max(c.zw, .00001)*a.xy+a.zw;
    if ((f&16) && ((int)floor(q.y)&1)) q.x += .5;
    if (f&4) q.x = 1-abs(2*frac(q.x*.5)-1);
    if (f&8) q.y = 1-abs(2*frac(q.y*.5)-1);
    return rpWrapUv(rpRotateUv(q,b.zw));
}

float3 rpRgbToHsv(float3 rgb) {
    float hi=max(rgb.r,max(rgb.g,rgb.b)), lo=min(rgb.r,min(rgb.g,rgb.b)), d=max(hi-lo,1.e-7);
    float hue=hi==rgb.r?(rgb.g-rgb.b)/d:(hi==rgb.g?2+(rgb.b-rgb.r)/d:4+(rgb.r-rgb.g)/d);
    return float3(frac(hue/6), hi>lo ? saturate(d/max(hi,1.e-7)) : 0, hi);
}

float3 rpHsvToRgb(float3 hsv) {
    float3 rgb=saturate(abs(frac(hsv.x+float3(0.,2./3.,1./3.))*6-3)-1);
    return hsv.z*lerp(1.0.xxx,rgb,saturate(hsv.y));
}

// 2D simplex lattice. Generate a gradient per corner, never a UV tile.
float rpSimplexCorner(int2 cell, float2 d) {
    uint h = (uint)cell.x * 374761393u + (uint)cell.y * 668265263u;
    h = (h ^ (h >> 13u)) * 1274126177u;
    h ^= (h >> 16u);
    float angle = (h & 65535u) * (TWO_PI / 65536.0f);
    float w = max(.5f - dot(d,d), 0.0f);
    w *= w;
    return w * w * dot(d, float2(cos(angle),sin(angle)));
}

float rpSimplex2D(float2 q, float4 a, float4 b, float4 c) {
    const float F = .3660254038f, G = .2113248654f;
    float2 p = q * b.z * b.w;
    float weight = 1, total = 0, sum = 0;
    [loop] for (uint octave=0; octave<(uint)a.w; ++octave) {
        int2 cell = (int2)floor(p + (p.x+p.y)*F);
        float2 d = p - cell + (cell.x+cell.y)*G;
        int2 stepCell = d.x>d.y ? int2(1,0) : int2(0,1);
        float n = rpSimplexCorner(cell,d)
                + rpSimplexCorner(cell+stepCell,d-stepCell+G)
                + rpSimplexCorner(cell+1,d-1+2*G);
        sum += n * weight;
        total += weight;
        weight *= a.y;
        p *= b.y;
    }
    float v = (.5f + 49.0f * sum / max(total, 1.e-6f)) * a.x + b.x;
    return pow(saturate(v),c.x);
}

// The layered toon path used _eval_2d_maya_ramp_np before direct shading.
// Preserve its wave direction and seeded value noise analytically at the hit.
float rpToonNoiseKnot(uint2 cell) {
    uint h = cell.x * 374761393u + cell.y * 668265263u;
    h = (h ^ (h >> 13u)) * 1274126177u;
    return ((h ^ (h >> 16u)) & 0xffffffu) * (2.0 / 16777215.0) - 1.0;
}

float rpToonRampNoise(float2 uv, float frequency) {
    float2 xy = uv * (4.0 + 8.0 * max(0.0, frequency));
    uint2 ij = asuint((int2)floor(xy));
    float2 t = smoothstep(0.0, 1.0, frac(xy));
    return lerp(lerp(rpToonNoiseKnot(ij), rpToonNoiseKnot(ij + uint2(1,0)), t.x),
                lerp(rpToonNoiseKnot(ij + uint2(0,1)), rpToonNoiseKnot(ij + 1u), t.x), t.y);
}

float4 rpProcedure(RtxWorldProjLayer pl, uint index, uint end, float2 uv, float4 src,
                   inout RPGraphStack stack, bool toon = false) {
    uint kind=pl.flags&127u, count=(pl.flags>>12u)&255u;
    if (count > end-index-1u) return float4(pl.color,1);
    float4 a=projParamVec(pl.worldToProjUv,0u), b=projParamVec(pl.worldToProjUv,1u);
    float4 c=projParamVec(pl.worldToProjUv,2u), d=projParamVec(pl.worldToProjUv,3u);
    bool connected=(kind==19u || kind==20u);
    if (connected) kind -= 17u;
    bool bulge=kind==21u;
    if (bulge) kind=3u;
    if (kind >= 12u) {
        if (kind == 22u) return a;
        if (kind == 23u) {
            float3 span=b.xyz-a.xyz;
            float3 t=saturate((src.rgb-a.xyz)/select(span==0.,1.0.xxx,span));
            return float4(select(span==0.,src.rgb,lerp(c.xyz,d.xyz,t)),1);
        }
        if (kind == 24u) {
            bool test=a.x==0 ? src.r==a.y : a.x==1 ? src.r!=a.y : a.x==2 ? src.r>a.y :
                      a.x==3 ? src.r>=a.y : a.x==4 ? src.r<a.y : src.r<=a.y;
            return float4(test ? b.rgb : c.rgb,1);
        }
        if (kind == 15u) return float4(pow(max(src.rgb,0),rcp(max(a.xyz,1.e-6))),1);
        if (kind == 16u) return dot(src.rgb, float3(.2126,.7152,.0722)).xxxx;
        if (kind == 26u) return src; // forward a compound input to the requested component
        float4 lhs=rpPop(stack);
        if (kind == 27u) {
            lhs[min((uint)a.x,2u)] = src.r;
            return lhs;
        }
        if (kind == 12u) return lerp(src,lhs,saturate(a.x));
        if (kind == 17u) return lerp(lhs,rpPop(stack),saturate(src.r));
        if (kind == 13u || kind == 18u) {
            float alpha=kind==13u ? a.x : src.r;
            float4 bottom=lhs;
            if (kind==18u) bottom=rpPop(stack);
            float3 col=kind==13u ? src.rgb : lhs.rgb;
            // Maya compositing uses premultiplied In/Out and preserves alpha
            // for all arithmetic blend modes, including signed subtraction.
            uint mode=(uint)a.y;
            if (mode==0u) return float4(col,alpha);
            if (mode==1u) return float4(lerp(bottom.rgb,col,alpha),alpha+bottom.a*(1-alpha));
            if (mode==2u) return bottom*alpha;
            if (mode==3u) return bottom*(1-alpha);
            if (mode==5u) bottom.rgb-=col*alpha;
            else if (mode==10u) bottom.rgb*=1+col*alpha;
            else if (mode==11u) bottom.rgb*=1-col*alpha;
            else bottom.rgb=applyMayaBlend(bottom.rgb,col,alpha,mode);
            return bottom;
        }
        if (kind==25u) return lhs+src;
        if (a.x==0) return lhs;
        if (a.x==2) return select(src==0.,0.0.xxxx,lhs/select(src==0.,1.0.xxxx,src));
        if (a.x==3) return pow(max(lhs,0),src);
        return lhs*src;
    }
    if (kind >= 7u) {
        if (kind == 7u) {
            float x=(a.w==1 ? uv.x : (a.w==2 ? uv.y : src.r)) + a.x*a.y;
            x=a.z==0 ? frac(x) : a.z==2 ? 1-abs(frac(x*.5)*2-1) : saturate(x);
            return float4(rpCurve(index+1u,count,x,false,stack),1);
        }
        float3 v=kind==11u ? rpRgbToHsv(src.rgb) : src.rgb;
        float3 t=saturate((v-a.x)/max(a.y-a.x,1.e-7));
        if (kind < 10u) {
            float3 y=rpCurve(index+1u,count,t.r,false,stack);
            if (kind==8u) y=lerp(a.z,a.w,y);
            return float4(y,1);
        }
        if (kind==11u) t.xy=v.xy;
        uint nr=min(count,(uint)b.x), ng=min(count-nr,(uint)b.y);
#if defined(RP_COMPACT)
        // Share one curve search for the three independent channel ranges.
        uint3 lengths=uint3(nr,ng,count-nr-ng);
        uint first=index+1u;
        float3 value=0;
        [loop] for (uint ch=0;ch<3u;++ch) {
            value[ch]=rpCurve(first,lengths[ch],t[ch],false,stack).r;
            first+=lengths[ch];
        }
#else
        float3 value=float3(rpCurve(index+1,nr,t.r,false,stack).r,
                            rpCurve(index+1+nr,ng,t.g,false,stack).r,
                            rpCurve(index+1+nr+ng,count-nr-ng,t.b,false,stack).r);
#endif
        if (kind==11u) return float4(rpHsvToRgb(float3(value.xy,lerp(a.z,a.w,value.z))),1);
        return float4(lerp(a.z,a.w,value),1);
    }
    if (count < 2u) return float4(pl.color,1);
    bool outside=false;
    float2 q;
    if (kind==1u && b.z!=0) q=src.rr; // samplerInfo.facingRatio
    else q=rpPlaceUv(uv,gProjLayers[index+1].worldToProjUv,outside);
    if (outside) {
        if (connected) rpPop(stack);
        return float4(pl.color,0);
    }
    float4x4 adjustment=gProjLayers[index+2].worldToProjUv;
    float4 gain=projParamVec(adjustment,0u), offs=projParamVec(adjustment,1u);
    float4 meta=projParamVec(adjustment,2u);
    float4 result=0;
    if (kind==1u) {
        if (any(a.zw)) {
            float2 wave = a.zw * sin(q.yx * TWO_PI);
            q = toon ? q + wave : rpWrapUv(q - wave);
        }
        float2 p=q-.5;
        float t=q.y;
        if (a.x==1) t=q.x;
        if (a.x==2) t=(q.x+q.y)*.5;
        if (a.x==3) t=dot(p,p)<1.e-16 ? 0 : frac(.5+atan2(p.x,p.y)/TWO_PI);
        if (a.x==4) t=length(p)*1.41421356;
        if (a.x==5) t=max(abs(p.x),abs(p.y))*2;
        if (b.x!=0) t+=b.x*(toon ? rpToonRampNoise(q,b.y) : gradNoise2D(q*(1+20*b.y)));
        float3 col=rpCurve(index+3,count-2,saturate(t),true,stack);
#if !defined(RP_COMPACT)
        if (a.x==6 || a.x==8) {
            float3 x=rpCurve(index+3,count-2,abs(p.x)*2,true,stack);
            float3 y=rpCurve(index+3,count-2,abs(p.y)*2,true,stack);
            col=a.x==6 ? x*y : (x+y)*.5;
        }
        if (a.x==7 && count>=6u) {
            float3 v0=rpKnot(index+3,stack).yzw;
            float3 v1=rpKnot(index+4,stack).yzw;
            float3 v2=rpKnot(index+5,stack).yzw;
            float3 v3=rpKnot(index+6,stack).yzw;
            col=lerp(lerp(v0,v1,q.x),lerp(v2,v3,q.x),q.y);
        }
#endif
        if (any(c.xyz)) col=rpHsvToRgb(rpRgbToHsv(col)+c.xyz*float3(
            gradNoise2D(q*(1+20*d.x)),gradNoise2D(q*(1+20*d.y)+17),gradNoise2D(q*(1+20*d.z)+43)));
        result=float4(col,dot(col,float3(.3,.59,.11)));
    } else if (kind==2u || kind==3u) {
        float2 edge=min(q,1-q);
        float width=max(c.z,1.e-8);
        float2 inner=saturate(.5+(edge-.5*c.xy)/width);
        float2 dist=min(edge,abs(q-.5));
        float k=min(.5,min(dist.x,dist.y)/width);
        float w=kind==2u ? .5+(((q.x<.5)==(q.y<.5)) ? k : -k)*a.w :
                         .5+(.5-inner.x*inner.y)*a.w;
        result=float4(lerp(connected ? src.rgb : b.xyz,connected ? stack.top.rgb : a.xyz,w),w);
        if (connected) rpPop(stack);
        if (bulge) {
            float2 z=(2*q-1)/max(1-c.xy,1.e-7);
            float2 swell=saturate(1-z*z);
            result=(swell.x*swell.y).xxxx;
        }
    } else if (kind==4u) {
        float2 st=q*2+c.zw*sin(q.yx*TWO_PI);
        float2 cell=floor(st);
        float2 rnd=float2(gradNoise2D(cell+.17),gradNoise2D(cell+.79));
        float2 w=saturate(c.xy+d.xx*rnd);
        float2 dist=abs(2*frac(st+d.zz*rnd)-1)/max(w,1.e-6);
        float2 light=sqrt(saturate(1-dist*dist))*(1+d.yy*rnd);
        bool over=((int)(cell.x+cell.y)&1)!=0;
        float3 color=meta.yzw;
        if (dist.x<1 && (over || dist.y>=1)) color=a.rgb*light.x;
        else if (dist.y<1) color=b.rgb*light.y;
        result=float4(color,dot(color,float3(.3,.59,.11)));
    } else if (kind==5u && a.w>0) {
        result=rpSimplex2D(q,a,b,c).xxxx;
    } else if (kind==5u) {
        bool unused;
        float v=evalMayaFractal2D(q,float4(1,1,0,0),float4(1,0,a.xy),b,c,unused);
        if (d.x!=0) v=pow(v,log2(max(.01,.5-.45*d.x))*(-1));
        result=v.xxxx;
    } else if (kind==6u) {
        result=sampleMatTex(pl.colorTexIdx,q);
    }
    uint mode=(uint)meta.x;
    if (mode&1u) result=1-result;
    result=result*gain+offs;
    if (mode&2u) result.a=dot(result.rgb,float3(.3,.59,.11));
    return result;
}
