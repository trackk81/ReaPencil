// GPU specialization for the Paint and LeafBreak OSL programs.
// The input layout and source fingerprints are defined in osl_preview.py.
// Position, incident vector, normals and distance are evaluated for each ray.
#include "osl_noise.hlsli"

float rpOSLRadius(float x, float y) { return length(float2(x, y)); }
float rpOSLMod(float x, float y) { return x - y * floor(x / y); }

float rpOSLCoverage(RtxWorldProjLayer pl, float2 uv, float3 p) {
    float4 range = projParamVec(pl.worldToProjUv, 0u);
    float a = sampleMatTex(pl.colorTexIdx, uv).a;
    float t = saturate((a - range.x) / max(range.y - range.x, 1e-6));
    float coverage = lerp(range.z, range.w, pl.outsideVal > 0 ? t*t*(3-2*t) : t);
    if (pl.alpha <= 0 || coverage <= 0) return saturate(coverage);
    float gate = rpOSLNoise(p*.091) + .29*(rpOSLNoise(p*.237)-.5)
                 + .25*(rpOSLNoise(p*.68)-.5);
    float west = 1-smoothstep(400.,570.,distance(p,gCamPos));
    return saturate(coverage * lerp(1.,smoothstep(.493+.072*west,.52+.072*west,gate),saturate(pl.alpha)));
}

float3 rpOSLPaint(RtxWorldProjLayer pl, float3 Pigment, float3 q, float3 nf,
                  float3 eye, float2 uv, inout uint rng) {
   float4 a0 = projParamVec(pl.worldToProjUv,0u);
   float4 a1 = projParamVec(pl.worldToProjUv,1u);
   float4 a2 = projParamVec(pl.worldToProjUv,2u);
   float4 a3 = projParamVec(pl.worldToProjUv,3u);
   int SurfaceID = (int)a0.x;
   uint options = (uint)a0.y;
   bool Ring = (options & 1u) != 0, Round = (options & 2u) != 0;
   bool Road = (options & 4u) != 0, FresnelLens = (options & 8u) != 0;
   float TextureStrength = a0.z, Aerial = a0.w, FoliageLevel = a1.x, GlassLight = a1.y;
   float3 Tooth = a3.xyz;
   if (pl.projTexIdx >= 0)
       Tooth = evalTriplanarDXR(pl.projTexIdx, q, nf, a2.xyz, 0, 0, a2.w).rgb;
   float3 Contact = pl.color;
   if (a1.z > 0)
       Contact = lerp(pl.color, float3(1,1,1), evalAmbientOcclusionDXR(q,nf,a1.z,a3.w,a1.w,false,rng));
   float3 Enamel = .5;
   if (Ring && pl.colorTexIdx >= 0) Enamel = sampleMatTex(pl.colorTexIdx,uv).rgb;
   float d = distance(q,gCamPos);
   float u = uv.x, v = uv.y;
   float h = max(0,q[1]);
   float y = max(0.,dot(Pigment,float3(.2126,.7152,.0722)));
   float haze = smoothstep(140.,4800.,d) * 0.20 + 0.39 * smoothstep(3300.,11000.,d);
   float lightness = clamp((h+10.)/(max(d,1.)),0.,1.);
   float face_view = clamp(abs(dot(nf,eye)),0.,1.);
   float3 paint = Pigment;
   float3 grain = max(float3(.04,.04,.04),Tooth*2.0);
   float ink = 0.;
   float lr = (-.756995*(q[0]-1827.8455)+.653421*(q[2]+3611.34))*.1;
   float depth = (.653421*(q[0]-1827.8455)+.756995*(q[2]+3611.34))*.1;
   float west = 1.-smoothstep(-19.,-5.,lr);
   float street = 1.-smoothstep(92.,340.,h);
   float paper=rpOSLNoise(q*1.13);
   float chalk=rpOSLNoise(float3(q[0]*.31,h*.14,q[2]*.31));
   if (SurfaceID>=4 && SurfaceID<=6) {
      // In the three leaf materials the atlas encodes both brushwork and crown depth.
      // Mid-scale colour masses bridge the many overlapping individual cards.
      float small = SurfaceID==5 ? .216 : .074;
      float m = rpOSLNoise(q*small);
      float clump = rpOSLNoise(q*(small*.46));
      float press = rpOSLNoise(q*(small*2.1));
      float t = .38*sqrt(y)+.137 + .217*(m-.5)+.393*(clump-.5)+.064*(press-.5);
      float3 a = float3(.016,.020,.016);
      float3 b = float3(.026,.041,.031);
      float3 c = float3(.069,.099,.076);
      float3 e = float3(.142,.18,.098);
      float3 f = float3(.228,.264,.153);
      if (SurfaceID==5) {
        a = float3(.015,.020,.014);
        b = float3(.032,.044,.031);
        c = float3(.076,.102,.072);
        e = float3(.139,.161,.091);
        t+=.029*smoothstep(4.,10.,h)-.018;
      }
      if (SurfaceID==6) {
        a=float3(.028,.026,.019);
        b=float3(.061,.067,.043);
        c=float3(.115,.107,.061);
        e=float3(.191,.169,.095);
        f=float3(.272,.231,.112);
        t-=.068;
      }
      if (SurfaceID==4) t+=.019+.056*(smoothstep(46.,63.,h)-.64);
      paint = lerp(a,b,smoothstep(.176,.192,t));
      paint = lerp(paint,c,smoothstep(.269,.284,t));
      paint = lerp(paint,e,smoothstep(.352,.371,t));
      paint = lerp(paint,f,smoothstep(.452,.477,t));
      paint *= FoliageLevel * (.862+.14*m+.15*clump);
      paint*=float3(1.075,1.044,.969);
      haze*=.24;
   } else if (SurfaceID==10) {
      // Real folded blades, inlaid amongst the card silhouettes.
      float groupTone = rpOSLNoise(q*.131);
      float lightPatch = smoothstep(.485,.525,groupTone+.087*(paper-.5));
      paint = Pigment*(.625+.422*lightPatch+.089*chalk);
      paint *= FoliageLevel;
      haze*=.3;
   } else if (SurfaceID==7) {
      // Two values of bark under cool sky light.
      float dry = rpOSLNoise(float3(q[0]*.44,q[1]*.045,q[2]*.44));
      paint = lerp(float3(.025,.021,.026),Pigment,.69)*(.753+.293*smoothstep(.39,.53,dry));
      paint += float3(.012,.013,.018)*smoothstep(.08,.147,y);
      haze *= .38;
   } else if (SurfaceID==1) {
      // Blue reflection fades near the street, darker recesses remain visible.
      float sky = smoothstep(.026,.66,lightness);
      float broad = rpOSLNoise(float3(q[0]*.0036,q[1]*.004,q[2]*.0038));
      float reflection = .26+.57*sky+.17*(1.-face_view);
      float3 reflected = lerp(float3(.088,.15,.209),float3(.195,.416,.694),sky);
      float glint = smoothstep(.61,.81,broad+.04*(1.-face_view));
      reflected += float3(.13,.12,.11)*glint;
      float quality = clamp(.30+1.35*sqrt(y),.34,1.);
      paint = lerp(paint,reflected*quality,.34*reflection);
      paint *= lerp(float3(1,1,1),grain,.84*TextureStrength) * GlassLight;
      // The reflected skyline is quieter around the opposite street corner.
      float3 rr=reflect(eye,nf);
      float sx=atan2(rr[0],rr[2])*3.1;
      float ridge=sx+.033*rr[1]+.0025*chalk;
      float roof = .19+.465*rpOSLCell(floor(ridge*2.8),23.);
      float silhouette = 1.-smoothstep(roof-.006,roof+.015,rr[1]);
      float shade = (.48+.42*rpOSLCell(floor(ridge*2.8),17.)) * silhouette;
      float shaft = smoothstep(.7,.78,rpOSLCell(floor(ridge*21.),1.));
      float col = .88+.23*broad-.26*shade+.12*shaft*shade;
      paint *= lerp(1.,col,1.-smoothstep(1100.,3300.,d));
      paint *= float3(1.02,1.008,.969);
      paint += float3(.066,.080,.077)*smoothstep(.61,.7,broad)*(1.-shade)*sky;
      paint += float3(.015,.017,.014)*shaft*smoothstep(.49,.61,broad)*sky;
      ink=.04;
   } else if (SurfaceID==2) {
      // An explicit enamel edge and a cool sheen keep the hoop legible against the sky.
      float streak = rpOSLNoise(q*.035);
      paint *= lerp(float3(1,1,1),grain,TextureStrength*.83)*(.85+.25*streak);
      float3 lightbar=normalize(float3(-.61,.21,-.78));
      float chrome=abs(dot(nf,lightbar));
      paint*=.77+.26*smoothstep(.16,.67,chrome)+.30*smoothstep(.91,.95,chrome);
      paint+=float3(.075,.081,.09)*smoothstep(.935,.99,chrome);
      paint += (.031+.14*y)*float3(.7,.84,1.)*smoothstep(.56,.93,1.-face_view)*(Ring?.29:1.);
      if (Round) {
         float3 vv=normalize(float3(-eye[2],0.,eye[0]));
         float w=-dot(nf,vv);
         float glow=exp(-((w-.28)*(w-.28)*11.2225));
         float roll=smoothstep(-.74,.12,w);
         float splash=smoothstep(-.04,.0,w)*(1.-smoothstep(.39,.51,w));
         paint=paint*(.586+.32*roll)+float3(.25,.269,.275)*glow+float3(.039,.039,.038)*splash;
         paint*=(.86+.23*streak+.082*(paper-.5)+.04*chalk);
         paint*=.82+.18*smoothstep(1.5,3.9,abs(h-77.));
      }
   } else if (SurfaceID==3 || SurfaceID==9) {
      paint *= lerp(float3(1,1,1),grain,TextureStrength*.89);
      if (SurfaceID==9) {
         float prismatic=rpOSLNoise(q*5.25);
         paint=paint*(.65+.74*prismatic)+.026*float3(.65,.72,.79)*smoothstep(.23,.9,1.-face_view);
         if (FresnelLens) {
           float r = 2.*rpOSLRadius(u-.5,v-.5);
           float lens = smoothstep(.54,.82,v+.21*(u-.5));
           float flutes = .43+.57*smoothstep(.06,.46,sin(90.*r));
           float dotrow = rpOSLRadius(rpOSLMod(u*14.+.5*rpOSLMod(floor(v*14.),2.),1.)-.5,rpOSLMod(v*14.,1.)-.5);
           float grid = 1.-smoothstep(.21,.33,dotrow);
           paint = Pigment * (.41 + .52*grid + .25*flutes + .39*(1.-v)) * (1.-.75*smoothstep(.84,.99,r));
           paint += float3(.074,.085,.095)*lens*(1.-smoothstep(.7,1.,r));
           paint += float3(.34,.36,.37)*(1.-smoothstep(.012,.038,abs(r-.804)))*smoothstep(.34,.61,u-v);
           paint += float3(.21,.23,.27)*(1.-smoothstep(.025,.076,rpOSLRadius(u-.34,v-.69)));
         }
      }
   } else if (SurfaceID==8) {
      float marks=rpOSLNoise(q*.013);
      paint *= .93 + .13*marks;
      if (Road) {
         paint *= float3(1.104,1.149,1.066);
         float swath = rpOSLNoise(float3(lr*.112,depth*.51,.6));
         paint *= .921+.17*swath;
      }
      haze*=.67;
   } else {
      float dry = rpOSLNoise(float3(q[0]*.053,q[1]*.021,q[2]*.053));
      float track = rpOSLNoise(float3(q[0]*.21,h*.008,q[2]*.21));
      float bloom = rpOSLNoise(q*.012);
      float pores = smoothstep(.68,.80,paper+.14*(chalk-.5)+.19*(dry-.5));
      paint *= lerp(float3(1,1,1),grain,1.08*TextureStrength)*(.872+.244*dry);
      paint *= 1.+TextureStrength*(.133*(track-.5)+.13*(bloom-.5)-.26*pores+.065*(paper-.5));
      paint *= float3(1.052,1.03,.995);
      paint *= .93+.10*smoothstep(36.,470.,h);
      ink=.044;
   }
   float east = smoothstep(.09,.56,-.756995*eye[0]+.653421*eye[2]);
   if(SurfaceID==0 || SurfaceID==1) {
      // Cooler half-light beneath the east and west office eaves.
      float balcony = (1.-smoothstep(170.,1280.,h))*(1.-smoothstep(830.,2300.,d));
      float key = dot(nf,normalize(float3(-.42,.16,-.87)));
      if (SurfaceID==0) paint*=.848+.32*smoothstep(.21,.7,key);
      if (SurfaceID==1) paint*=.83+.27*smoothstep(.14,.52,key)+.117*lightness;
      paint *= lerp(float3(1,1,1),float3(.80,.865,.965),east*(.5+.5*balcony));
      paint *= lerp(float3(1,1,1),float3(.83,.875,.937),balcony);
      // Graphic cut of the adjoining tower and a broken wash at pavement level.
      float scarp = .58*lr+.81*depth+.023*h;
      float terrace = smoothstep(.5,.54,rpOSLNoise(q*.029)+.107*(chalk-.5));
      float screen = smoothstep(-6.,-5.79,scarp)*west*(1.-smoothstep(4.,4.25,scarp));
      float deep = .72*screen+.28*terrace*street;
      float framing = smoothstep(26.,51.,abs(lr))*(1.-smoothstep(690.,1840.,d));
      float corner = max(deep,.57*street*framing);
      paint *= lerp(float3(1,1,1),float3(.63,.704,.794),corner);
      paint *= lerp(float3(1,1,1),float3(.859,1.002,1.152),east*(1.-smoothstep(800.,1150.,d)));
      // Separate the sunward curtain and return of the west curtain wall.
      float edgeWest=lr*.8683+depth*.496;
      float fascia=1.-smoothstep(-23.3,-23.1,edgeWest);
      float sidewall=west*(1.-fascia)*smoothstep(-21.,-20.3,edgeWest)*(1.-smoothstep(-18.,-15.,edgeWest));
      float row=1.-smoothstep(950.,1450.,d);
      if (SurfaceID==0) paint*=1.+.329*smoothstep(65.,150.,h)*west*fascia*(1.-corner);
      else {
          float cool = west*row*fascia;
          float bright = smoothstep(.068,.237,y);
          paint*=1.+(-.138+.248*bright)*smoothstep(127.,276.,h)*cool;
          float shimmer = smoothstep(-47.,-46.4,edgeWest-.024*h)*(1.-smoothstep(-43.,-42.96,edgeWest-.024*h));
          paint += float3(.13,.125,.093)*shimmer*cool*smoothstep(62.,179.,h);
          float wet = (1.-smoothstep(-44.,-43.2,edgeWest+.007*h))*.85+.15*chalk;
          paint = lerp(paint,float3(.239,.302,.331),.29*wet*cool*smoothstep(71.,144.,h));
      }
      paint*=1.-.47*sidewall*row;
      if (SurfaceID==0) paint*=lerp(float3(1,1,1),float3(1.094,1.058,.978),west*fascia*row);
      float gable=west*smoothstep(29.,32.,depth)*(1.-smoothstep(46.,48.,depth))*(1.-smoothstep(79.,110.,h));
      if (h<24. && SurfaceID==0) paint*=lerp(float3(1,1,1),float3(.338,.457,.61),gable);
      else if (SurfaceID==0) paint*=1.+.55*gable;
      float eastward=smoothstep(50.,58.,lr)*smoothstep(127.,281.,h)*row;
      paint=lerp(paint,float3(.174,.342,.618),(.24+.07*chalk)*eastward);
      // Bring the civic podium into cool shade below the eaves.
      float plaza = smoothstep(48.,54.,depth)*(1.-smoothstep(108.,128.,depth))*(1.-smoothstep(16.,37.,abs(lr)))*(1.-smoothstep(72.,87.,h));
      paint*=lerp(float3(1,1,1),float3(.54,.59,.69),plaza);
   }
   if (Ring) {
      paint *= lerp(float3(1,1,1),2.*Enamel,TextureStrength);
      paint *= .934+.11*paper;
      float low=1.-smoothstep(0.,36.,depth);
      if (SurfaceID==2) paint *= lerp(float3(1.30,1.34,1.36),float3(.834,.864,.91),low);
      else paint*=.876;
   }
   if(SurfaceID==0 && y>.8) paint *= .89;
   paint *= 1.-ink*smoothstep(.64,.94,1.-face_view);
   float veil = min(.78,Aerial*haze);
   float3 air = lerp(float3(.344,.423,.53),float3(.445,.58,.71),lightness);
   float3 Painted = lerp(paint*Contact,air,veil);
   // Let the asphalt meet the low winter haze at the remote edge of the survey.
   if (SurfaceID==8) {
      float horizon = Aerial * smoothstep(2300.,11500.,d);
      Painted = lerp(Painted,float3(.275,.361,.487),min(1.,horizon));
   }
   return Painted;
}
