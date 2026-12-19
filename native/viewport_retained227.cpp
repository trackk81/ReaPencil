// Retained GPU line implementation under validation; CPU rendering is independent.
#define NOMINMAX
#include <windows.h>
#include <GL/gl.h>
#include <cstdint>
#include <thread>
#include <atomic>
#include <mutex>
#include <chrono>
#include <maya/MFnPlugin.h>
#include <maya/MDrawRegistry.h>
#include <maya/MPxSubSceneOverride.h>
#include <maya/MShaderManager.h>
#include <maya/MGlobal.h>
#include <maya/MDagPath.h>
#include <maya/MItDag.h>
#include <maya/MFrameContext.h>
#include <maya/MSelectionMask.h>
#include <maya/MFnCamera.h>
#include <maya/MFnDependencyNode.h>
#include <maya/MObjectHandle.h>
#include <maya/MStateManager.h>
#include <maya/MDrawContext.h>
#include <maya/MUIDrawManager.h>
#include <maya/MPointArray.h>
#include <maya/MTextureManager.h>
#include <maya/MRenderTargetManager.h>
#include <unordered_map>
#include <algorithm>
#include <stdexcept>
#include <vector>
#include <memory>
#include <cstring>
#include <sstream>
#include <string>
#include <cmath>
#include <cctype>
using namespace MHWRender;
struct ProfileRange {size_t first,count,slow;int64_t owner;};
struct ProfileData {std::vector<ProfileRange> ranges;std::vector<double> world;std::vector<int64_t> ids,flags;std::vector<float> normals,fixed;};
struct GPUGroup;
struct Group {std::shared_ptr<GPUGroup> uploaded;int alpha=-1;ProfileData profile;std::vector<float> positions,a,neighbors,mapUV;float width,color[4];unsigned style;MBoundingBox box;};
struct Style {int colorMap=-1,widthMap=-1;float mapAmount[2]={0,0},mapDash[2]={0,0};int mapFacing=0;bool surface=false,profiled=false;std::vector<float> table;unsigned nw=0,na=0,revision=0,uploaded=~0u;double angles[3]={-30,90,0};int outline=0;MTexture* texture=nullptr; MTexture* brushTexture=nullptr; std::vector<unsigned char> brush; unsigned brushWidth=0,brushHeight=0,brushRevision=0,brushUploaded=~0u; float brushParams[4]={0,1,1,24}; float patternParams[4]={0,20,3,0.6f}; float brushScale=1,brushOpacity=1;float width=0,color[4]={0,0,0,1};float depth[4]={0,0,1,1};float alphaDepth[4]={0,0,1,1};};
static std::vector<Style> styles;
struct AlphaMask {std::vector<float> distance;unsigned w,h;MTexture* texture=nullptr;};
static std::vector<AlphaMask> alphaMasks;
static std::string alphaEffect;
static int alphaDepthPhase=0;
extern "C" __declspec(dllexport) void rt_alpha_phase(int enabled){alphaDepthPhase=enabled;}
extern "C" __declspec(dllexport) void rt_alpha_effect(const char* path){alphaEffect=path;}
// Exact squared Euclidean distance transform. Scratch storage is reused per row.
static void alphaDistance1D(const float* f,float* d,int n,std::vector<int>& v,std::vector<double>& z){
 int k=0;v[0]=0;z[0]=-1e30;z[1]=1e30;
 for(int q=1;q<n;q++){double t;
  do{int p=v[k];t=((double(f[q])+double(q)*q)-(double(f[p])+double(p)*p))/(2.*(q-p));if(t<=z[k])--k;else break;}while(k>=0);
  ++k;v[k]=q;z[k]=t;z[k+1]=1e30;
 }
 k=0;for(int q=0;q<n;q++){while(z[k+1]<q)++k;double x=q-v[k];d[q]=float(x*x+f[v[k]]);}
}
extern "C" __declspec(dllexport) int rt_alpha_mask(const float* a,unsigned w,unsigned h,float threshold){
 try{if(!a||!w||!h||w>4096||h>4096)return -1;
  unsigned W=w+2,H=h+2;std::vector<float> f(size_t(W)*H),tmp(f.size()),d(f.size()),row(std::max(W,H)),out(row.size());
  std::vector<int> v(row.size());std::vector<double> z(row.size()+1);AlphaMask result;result.w=w;result.h=h;result.distance.resize(size_t(w)*h);
  for(int inside=0;inside<2;inside++){
   for(unsigned y=0;y<H;y++)for(unsigned x=0;x<W;x++){bool bit=x>0&&y>0&&x<=w&&y<=h&&a[(y-1)*w+x-1]>=threshold;f[size_t(y)*W+x]=(bit==bool(inside))?0.f:1e12f;}
   for(unsigned y=0;y<H;y++)alphaDistance1D(f.data()+size_t(y)*W,tmp.data()+size_t(y)*W,int(W),v,z);
   for(unsigned x=0;x<W;x++){for(unsigned y=0;y<H;y++)row[y]=tmp[size_t(y)*W+x];alphaDistance1D(row.data(),out.data(),int(H),v,z);for(unsigned y=0;y<H;y++)d[size_t(y)*W+x]=out[y];}
   for(unsigned y=0;y<h;y++)for(unsigned x=0;x<w;x++){size_t i=size_t(y)*w+x;bool bit=a[i]>=threshold;if(bit!=bool(inside))result.distance[i]=(bit?1.f:-1.f)*std::max(0.f,std::sqrt(d[size_t(y+1)*W+x+1])-.5f);}
  }
  alphaMasks.push_back(std::move(result));return int(alphaMasks.size()-1);
 }catch(...){return -1;}
}
static void uploadAlpha(){auto manager=MRenderer::theRenderer()->getTextureManager();
 for(size_t i=0;i<alphaMasks.size();i++){auto& a=alphaMasks[i];if(a.texture)continue;MTextureDescription d;d.setToDefault2DTexture();d.fWidth=a.w;d.fHeight=a.h;d.fFormat=kR32_FLOAT;d.fBytesPerRow=a.w*4;d.fBytesPerSlice=d.fBytesPerRow*a.h;
  a.texture=manager->acquireTexture((std::string("ReaAlpha_")+std::to_string(i)).c_str(),d,a.distance.data(),false);if(!a.texture)throw std::runtime_error("Alpha texture allocation failed");std::vector<float>().swap(a.distance);
 }
}

static unsigned activeStyle=0,styleVersion=0,profileBoundsVersion=0;
static bool profileFrustum=true;
extern "C" __declspec(dllexport) void rt_profile_frustum(int enabled){profileFrustum=enabled!=0;++profileBoundsVersion;}
struct LegacyGroup {
    MPointArray points;MColor color,hiddenColor;float width;bool hidden,dashed;
    LegacyGroup(const double* p,unsigned n,float w,const float* c,bool h,const float* hc,bool d):
        points(reinterpret_cast<const double(*)[4]>(p),n),color(c[0],c[1],c[2],1),hiddenColor(hc[0],hc[1],hc[2],1),width(w),hidden(h),dashed(d){}
};
using LegacyFrame=std::vector<LegacyGroup>;
static std::shared_ptr<LegacyFrame> legacyPending,legacyCurrent;
static bool retainedMode=true;
// rt_reuse indices refer to the last Python submission. Maya can coalesce
// several submissions before uploading any of them to its VP2 render items.
static std::vector<std::shared_ptr<Group>> groups, submittedGroups;
static MMatrix vp;static int vw=0,vh=0;static unsigned version=0;
static size_t lastGroup=0,lastStart=0;
static std::string effect,profileEffect,surfaceEffect,surfaceProfileEffect,brushEffect;
struct BrushMap {std::vector<float> pixels;unsigned w=0,h=0,revision=0,uploaded=~0u;MTexture* texture=nullptr;};
static std::vector<BrushMap> brushMaps;
extern "C" __declspec(dllexport) void rt_map_texture(unsigned id,const float* p,unsigned w,unsigned h,unsigned revision){
    if(id>=256 || !w || !h || w>1024 || h>1024)return;
    if(brushMaps.size()<=id)brushMaps.resize(id+1);auto& m=brushMaps[id];
    if(m.revision==revision && m.w==w && m.h==h)return;
    m.w=w;m.h=h;m.revision=revision;m.pixels.assign(p,p+size_t(w)*h*4);
}
extern "C" __declspec(dllexport) void rt_style_maps(unsigned id,int color,int width,float ca,float wa,int facing){
    if(styles.size()<=id)styles.resize(id+1);auto& s=styles[id];
    s.colorMap=color;s.widthMap=width;s.mapAmount[0]=ca;s.mapAmount[1]=wa;s.mapFacing=facing;++styleVersion;
}
extern "C" __declspec(dllexport) void rt_map_dash(unsigned id,float length,float gap){if(styles.size()<=id)styles.resize(id+1);styles[id].mapDash[0]=length;styles[id].mapDash[1]=gap;}
extern "C" __declspec(dllexport) void rt_map_uv(const float* uv,unsigned count){
    auto& g=*groups.at(lastGroup);g.mapUV.resize(g.positions.size()/3*4,0);
    std::copy_n(uv,size_t(count)*8,g.mapUV.data()+lastStart*4);
}
extern "C" __declspec(dllexport) void rt_map_uv_vertices(const float* uv,unsigned count){
    auto& g=*groups.back();g.mapUV.assign(uv,uv+size_t(count)*4);
}
static void uploadBrushMaps(){
    auto manager=MRenderer::theRenderer()->getTextureManager();
    for(size_t i=0;i<brushMaps.size();i++){auto& m=brushMaps[i];if(!m.w || m.uploaded==m.revision)continue;
        if(m.texture){manager->releaseTexture(m.texture);m.texture=nullptr;}
        MTextureDescription d;d.setToDefault2DTexture();d.fWidth=m.w;d.fHeight=m.h;d.fFormat=kR32G32B32A32_FLOAT;d.fBytesPerRow=m.w*16;d.fBytesPerSlice=d.fBytesPerRow*m.h;
        m.texture=manager->acquireTexture((std::string("ReaBrushMap227_")+std::to_string(i)+"_"+std::to_string(m.revision)).c_str(),d,m.pixels.data(),false);
        if(!m.texture)throw std::runtime_error("Brush map allocation failed");m.uploaded=m.revision;std::vector<float>().swap(m.pixels);
    }
}
static bool mapped(const Style& s){return s.colorMap>=0 || s.widthMap>=0 || s.mapFacing!=0;}
static std::string mapEffect(const std::string& base,const Style& s){return mapped(s)?base.substr(0,base.size()-6)+"_maps227.ogsfx":base;}
static void mapUniforms(MShaderInstance* shader,const Style& s){
    shader->setParameter("mapAmounts",s.mapAmount);shader->setParameter("mapFacing",s.mapFacing);shader->setParameter("mapDash",s.mapDash);
    int ids[2]={s.colorMap,s.widthMap};const char* names[2]={"colorMapTexture","widthMapTexture"};
    for(int i=0;i<2;i++)if(ids[i]>=0 && size_t(ids[i])<brushMaps.size()){MTextureAssignment a;a.texture=brushMaps[ids[i]].texture;if(a.texture)shader->setParameter(names[i],a);}
}

extern "C" __declspec(dllexport) void rt_brush_effect(const char* path){brushEffect=path;}
extern "C" __declspec(dllexport) void rt_surface_effect(const char* base,const char* profiled){surfaceEffect=base;surfaceProfileEffect=profiled;}
using Coordinates=int(*)(const double*,const double*,const int64_t*,const int64_t*,const double*,int64_t,int,int,int,double,double,double*);
static Coordinates profileCoordinates=nullptr;
extern "C" __declspec(dllexport) void rt_profile_effect(const char* path,const wchar_t* library){
    profileEffect=path;if(profileCoordinates)return;auto module=LoadLibraryW(library);if(module)profileCoordinates=reinterpret_cast<Coordinates>(GetProcAddress(module,"rp_profile_coordinates"));
}
extern "C" __declspec(dllexport) void rt_style_profiles(unsigned id,int active,const float* table,unsigned nw,unsigned na,const double* angles,int outline){
    if(styles.size()<=id)styles.resize(size_t(id)+1);auto& s=styles[id];s.profiled=active!=0;s.nw=nw;s.na=na;s.outline=outline;
    std::copy(angles,angles+3,s.angles);size_t count=size_t(std::max(nw,na))*4;
    if(s.table.size()!=count||std::memcmp(s.table.data(),table,count*sizeof(float))){s.table.assign(table,table+count);++s.revision;}
}

extern "C" __declspec(dllexport) void rt_profile_metadata(const double* world,const int64_t* ids,const int64_t* flags,unsigned n){
    auto& g=*groups.at(lastGroup);auto& p=g.profile;
    p.ranges.push_back({p.flags.size(),n,size_t(std::count_if(flags,flags+n,[](int64_t f){return !(f&(512|1024));})),int64_t(int(g.a[lastStart*4+3]+.5f)>>1)});
    p.world.insert(p.world.end(),world,world+size_t(n)*6);p.ids.insert(p.ids.end(),ids,ids+size_t(n)*2);p.flags.insert(p.flags.end(),flags,flags+n);
    p.normals.insert(p.normals.end(),g.a.begin()+lastStart*4,g.a.end());p.fixed.resize(p.flags.size()*2,0.f);
}
// Explicit drawing coordinates remain attached to the stroke, not camera tracing.
extern "C" __declspec(dllexport) void rt_profile_fixed(const float* u,unsigned n){
    auto& p=groups.at(lastGroup)->profile;
    if(size_t(n)>p.flags.size())throw std::runtime_error("Invalid surface profile coordinates");
    std::copy(u,u+size_t(n)*2,p.fixed.end()-size_t(n)*2);
}
extern "C" __declspec(dllexport) void rt_style_brush(unsigned id,const float* params,float scale,float opacity,const unsigned char* mask,unsigned w,unsigned h){
    auto& s=styles.at(id);
    std::copy_n(params,4,s.brushParams);s.brushScale=scale;s.brushOpacity=opacity;++styleVersion;
    size_t count=size_t(w)*h;
    if(s.brushWidth==w && s.brushHeight==h && (!count || std::equal(s.brush.begin(),s.brush.end(),mask)))return;
    s.brushWidth=w;s.brushHeight=h;
    if(count)s.brush.assign(mask,mask+count);else s.brush.clear();
    ++s.brushRevision;
}
extern "C" __declspec(dllexport) void rt_style_pattern(unsigned id,float pattern,float period,float amplitude,float dashRatio){
    auto& s=styles.at(id);
    s.patternParams[0]=pattern;
    s.patternParams[1]=std::max(period,1.0f);
    s.patternParams[2]=amplitude;
    s.patternParams[3]=std::clamp(dashRatio,0.05f,0.98f);
    ++styleVersion;
}
static void uploadBrush(Style& s,MTextureManager* manager){
    if(s.brushUploaded==s.brushRevision)return;
    if(s.brushTexture){manager->releaseTexture(s.brushTexture);s.brushTexture=nullptr;}
    if(!s.brush.empty()){
        MTextureDescription d;d.setToDefault2DTexture();d.fWidth=s.brushWidth;d.fHeight=s.brushHeight;
        d.fFormat=kR8G8B8A8_UNORM;d.fBytesPerRow=s.brushWidth*4;d.fBytesPerSlice=d.fBytesPerRow*s.brushHeight;
        std::vector<unsigned char> rgba(s.brush.size()*4,255);
        for(size_t i=0;i<s.brush.size();++i)rgba[i*4+3]=s.brush[i];
        auto name=std::string("ReaPencil_brush_")+std::to_string(&s-styles.data())+"_"+std::to_string(s.brushRevision);
        s.brushTexture=manager->acquireTexture(name.c_str(),d,rgba.data(),false);
        if(!s.brushTexture)throw std::runtime_error("Brush texture allocation failed");
    }
    s.brushUploaded=s.brushRevision;
}
static void brushUniforms(MShaderInstance* shader,Style& s){
    if((s.brushParams[0]<=0&&s.patternParams[0]<=0)||s.profiled||s.surface)return;
    shader->setParameter("brushParams",s.brushParams);
    shader->setParameter("patternParams",s.patternParams);
    shader->setParameter("brushScale",s.brushScale);
    shader->setParameter("brushOpacity",s.brushOpacity);
    MTextureAssignment a;a.texture=s.brushTexture;
    if(a.texture)shader->setParameter("brushTexture",a);
}
static void uploadProfiles(){
    auto manager=MRenderer::theRenderer()->getTextureManager();
    for(auto& s:styles){uploadBrush(s,manager);if(!s.profiled||s.uploaded==s.revision)continue;
        MTextureDescription d;d.setToDefault2DTexture();d.fWidth=1024;d.fHeight=(std::max(s.nw,s.na)+1023)/1024;
        d.fFormat=kR32G32B32A32_FLOAT;d.fBytesPerRow=1024*16;d.fBytesPerSlice=d.fBytesPerRow*d.fHeight;
        auto pixels=s.table;pixels.resize(size_t(d.fWidth)*d.fHeight*4);
        if(s.texture)manager->releaseTexture(s.texture);
        auto name=std::string("ReaPencil_profile_")+std::to_string(&s-styles.data())+"_"+std::to_string(s.revision);s.texture=manager->acquireTexture(name.c_str(),d,pixels.data(),false);if(!s.texture)throw std::runtime_error("Profile texture allocation failed");s.uploaded=s.revision;
    }
}
static void profileUniforms(MShaderInstance* shader,Style& s){
    if(!s.profiled)return;MTextureAssignment a;a.texture=s.texture;shader->setParameter("profileTexture",a);
    shader->setParameter("widthKnotCount",int(s.nw));shader->setParameter("alphaKnotCount",int(s.na));
}
extern "C" __declspec(dllexport) void rt_edge_positions(const double* vertices,const int* topology,unsigned count,double* points,float* normals){
    for(unsigned i=0;i<count;i++){
        const int* ids=topology+i*8;
        for(int endpoint=0;endpoint<2;endpoint++){
            const double* p=vertices+ids[endpoint]*3;
            for(int k=0;k<3;k++)points[i*6+endpoint*3+k]=p[k];
            float* n=normals+i*8+endpoint*4;const int* triangle=ids+2+endpoint*3;
            if(triangle[0]<0){n[0]=n[1]=n[2]=0;continue;}
            const double *a=vertices+triangle[0]*3,*b=vertices+triangle[1]*3,*c=vertices+triangle[2]*3;
            double u[3],v[3],q[3];for(int k=0;k<3;k++){u[k]=b[k]-a[k];v[k]=c[k]-a[k];}
            for(int k=0;k<3;k++)q[k]=u[(k+1)%3]*v[(k+2)%3]-u[(k+2)%3]*v[(k+1)%3];
            double length=std::max(1e-30,std::sqrt(q[0]*q[0]+q[1]*q[1]+q[2]*q[2]));
            for(int k=0;k<3;k++)n[k]=float(q[k]/length);
        }
    }
}
extern "C" __declspec(dllexport) void rt_transform_edges(
    const double* localPoints,
    const float* localParams,
    unsigned count,
    const double* mat4x4,
    double* outPoints,
    float* outParams)
{
    const double m00 = mat4x4[0], m01 = mat4x4[1], m02 = mat4x4[2];
    const double m10 = mat4x4[4], m11 = mat4x4[5], m12 = mat4x4[6];
    const double m20 = mat4x4[8], m21 = mat4x4[9], m22 = mat4x4[10];
    const double tx  = mat4x4[12], ty = mat4x4[13], tz = mat4x4[14];
    // Exact 3x3 cofactor matrix = det(M3) * inv(M3)^T (automatically preserves winding sign under reflection).
    const float n00 = float(m11 * m22 - m12 * m21);
    const float n01 = float(m12 * m20 - m10 * m22);
    const float n02 = float(m10 * m21 - m11 * m20);
    const float n10 = float(m21 * m02 - m22 * m01);
    const float n11 = float(m22 * m00 - m20 * m02);
    const float n12 = float(m20 * m01 - m21 * m00);
    const float n20 = float(m01 * m12 - m02 * m11);
    const float n21 = float(m02 * m10 - m00 * m12);
    const float n22 = float(m00 * m11 - m01 * m10);
    for (unsigned i = 0; i < count; ++i) {
        const double* lp = localPoints + size_t(i) * 6;
        double* op = outPoints + size_t(i) * 6;
        const float* ln = localParams + size_t(i) * 8;
        float* on = outParams + size_t(i) * 8;
        for (int e = 0; e < 2; ++e) {
            const double x = lp[e * 3 + 0], y = lp[e * 3 + 1], z = lp[e * 3 + 2];
            op[e * 3 + 0] = x * m00 + y * m10 + z * m20 + tx;
            op[e * 3 + 1] = x * m01 + y * m11 + z * m21 + ty;
            op[e * 3 + 2] = x * m02 + y * m12 + z * m22 + tz;
            const float nx = ln[e * 4 + 0], ny = ln[e * 4 + 1], nz = ln[e * 4 + 2];
            const float rx = nx * n00 + ny * n10 + nz * n20;
            const float ry = nx * n01 + ny * n11 + nz * n21;
            const float rz = nx * n02 + ny * n12 + nz * n22;
            const float lenSq = rx * rx + ry * ry + rz * rz;
            if (lenSq > 1e-24f) {
                const float invLen = 1.0f / std::sqrt(lenSq);
                on[e * 4 + 0] = rx * invLen;
                on[e * 4 + 1] = ry * invLen;
                on[e * 4 + 2] = rz * invLen;
            } else {
                on[e * 4 + 0] = 0.0f;
                on[e * 4 + 1] = 0.0f;
                on[e * 4 + 2] = 0.0f;
            }
        }
    }
}
extern "C" __declspec(dllexport) void rt_edge_positions_crease(
    const double* vertices,
    const int* faceStarts,
    const int* faceCounts,
    const int* faceFlat,
    unsigned numFaces,
    const int* topology,
    const int* staticBase,
    const uint8_t* creaseEligible,
    const int* owners,
    const double* cosMin,
    const double* cosMax,
    unsigned count,
    double* outPoints,
    float* outParams,
    int* outStaticFlags,
    uint8_t* outDynamic)
{
    std::vector<double> fn(size_t(numFaces) * 3, 0.0);
    for (unsigned f = 0; f < numFaces; ++f) {
        const int s = faceStarts[f];
        const int k = faceCounts[f];
        double nx = 0.0, ny = 0.0, nz = 0.0;
        if (k == 4) {
            const double* p0 = vertices + size_t(faceFlat[s + 0]) * 3;
            const double* p1 = vertices + size_t(faceFlat[s + 1]) * 3;
            const double* p2 = vertices + size_t(faceFlat[s + 2]) * 3;
            const double* p3 = vertices + size_t(faceFlat[s + 3]) * 3;
            const double ux = p2[0] - p0[0], uy = p2[1] - p0[1], uz = p2[2] - p0[2];
            const double vx = p3[0] - p1[0], vy = p3[1] - p1[1], vz = p3[2] - p1[2];
            nx = uy * vz - uz * vy;
            ny = uz * vx - ux * vz;
            nz = ux * vy - uy * vx;
        } else if (k == 3) {
            const double* p0 = vertices + size_t(faceFlat[s + 0]) * 3;
            const double* p1 = vertices + size_t(faceFlat[s + 1]) * 3;
            const double* p2 = vertices + size_t(faceFlat[s + 2]) * 3;
            const double ux = p1[0] - p0[0], uy = p1[1] - p0[1], uz = p1[2] - p0[2];
            const double vx = p2[0] - p0[0], vy = p2[1] - p0[1], vz = p2[2] - p0[2];
            nx = uy * vz - uz * vy;
            ny = uz * vx - ux * vz;
            nz = ux * vy - uy * vx;
        } else if (k > 2) {
            for (int j = 0; j < k; ++j) {
                const double* a = vertices + size_t(faceFlat[s + j]) * 3;
                const double* b = vertices + size_t(faceFlat[s + ((j + 1) % k)]) * 3;
                nx += a[1] * b[2] - a[2] * b[1];
                ny += a[2] * b[0] - a[0] * b[2];
                nz += a[0] * b[1] - a[1] * b[0];
            }
        }
        const double len = std::max(1e-30, std::sqrt(nx * nx + ny * ny + nz * nz));
        fn[size_t(f) * 3 + 0] = nx / len;
        fn[size_t(f) * 3 + 1] = ny / len;
        fn[size_t(f) * 3 + 2] = nz / len;
    }
    for (unsigned i = 0; i < count; ++i) {
        const int* ids = topology + size_t(i) * 10;
        for (int endpoint = 0; endpoint < 2; ++endpoint) {
            const double* p = vertices + size_t(ids[endpoint]) * 3;
            double* op = outPoints + size_t(i) * 6 + endpoint * 3;
            op[0] = p[0]; op[1] = p[1]; op[2] = p[2];
            float* n = outParams + size_t(i) * 8 + endpoint * 4;
            const int* tri = ids + 2 + endpoint * 3;
            if (tri[0] < 0) {
                n[0] = n[1] = n[2] = 0.0f;
                continue;
            }
            const double* a = vertices + size_t(tri[0]) * 3;
            const double* b = vertices + size_t(tri[1]) * 3;
            const double* c = vertices + size_t(tri[2]) * 3;
            const double ux = b[0] - a[0], uy = b[1] - a[1], uz = b[2] - a[2];
            const double vx = c[0] - a[0], vy = c[1] - a[1], vz = c[2] - a[2];
            const double qx = uy * vz - uz * vy;
            const double qy = uz * vx - ux * vz;
            const double qz = ux * vy - uy * vx;
            const double length = std::max(1e-30, std::sqrt(qx * qx + qy * qy + qz * qz));
            n[0] = float(qx / length);
            n[1] = float(qy / length);
            n[2] = float(qz / length);
        }
        int sf = staticBase[i];
        if (creaseEligible[i]) {
            const int f0 = ids[8], f1 = ids[9];
            if (f0 >= 0 && f1 >= 0) {
                const double* n0 = fn.data() + size_t(f0) * 3;
                const double* n1 = fn.data() + size_t(f1) * 3;
                const double d = n0[0] * n1[0] + n0[1] * n1[1] + n0[2] * n1[2];
                const int own = owners[i];
                if (d < cosMin[own] && d >= cosMax[own]) {
                    sf |= 8;
                }
            }
        }
        outStaticFlags[i] = sf;
        outDynamic[i] = (sf == 0) ? 1 : 0;
    }
}
struct Scope {std::vector<float> values;unsigned revision=0,uploaded=~0u;MTexture* texture=nullptr;bool restrictive=false;};
static std::unordered_map<std::string,Scope> scopes;
static bool checkCenterDepth=true;
static bool allowMSAADepth=true;
extern "C" __declspec(dllexport) void rt_msaa_depth(int enabled){allowMSAADepth=enabled!=0;}
static int depthStatus=0;
static std::unordered_map<std::string,unsigned> drawDestinations;
extern "C" __declspec(dllexport) void rt_reset_draw_log(){drawDestinations.clear();}
extern "C" __declspec(dllexport) const char* rt_draw_log(){static std::string result;result.clear();for(auto& item:drawDestinations)result+=item.first+"="+std::to_string(item.second)+"\n";return result.c_str();}
extern "C" __declspec(dllexport) void rt_scope(const char* panel,const float* values,unsigned count){
    auto& scope=scopes[panel];
    if(scope.values.size()==count && !std::memcmp(scope.values.data(),values,count*sizeof(float)))return;
    scope.values.assign(values,values+count);scope.restrictive=std::any_of(values,values+count,[](float v){return v<.5f;});++scope.revision;
}
extern "C" __declspec(dllexport) void rt_depth_mode(int enabled){checkCenterDepth=enabled!=0;}
extern "C" __declspec(dllexport) int rt_depth_status(){return depthStatus;}
// Camera-independent geometry for verifying occlusion between thin planar sheets.
static MTexture* sheetTexture=nullptr;
static std::vector<float> sheetPixels;
static float sheetLayout[4]={};
static unsigned sheetWidth=0,sheetHeight=0;
static bool sheetUploadPending=false;
static uint64_t sheetRevision=0;

extern "C" __declspec(dllexport) void rt_sheet_atlas(const float* nodes,unsigned nodeCount,
        const float* planes,unsigned sheetCount,const float* edges,unsigned edgeCount,unsigned ownerCount){
    sheetUploadPending=true;
    sheetWidth=sheetHeight=0;
    std::fill_n(sheetLayout,4,0.f);
    sheetPixels.clear();
    size_t planeOffset=size_t(ownerCount)+2ull*nodeCount;
    size_t edgeOffset=planeOffset+3ull*sheetCount;
    size_t texels=edgeOffset+edgeCount;
    if(!nodes||!planes||!edges||sheetCount<2||!nodeCount||!edgeCount||!ownerCount||texels>4096ull*4096)return;
    try {
        unsigned width=unsigned(std::min<size_t>(4096,texels));
        unsigned height=unsigned((texels+width-1)/width);
        sheetPixels.resize(size_t(width)*height*4,0.f);
        for(unsigned i=0;i<sheetCount;++i){
            unsigned owner=unsigned(planes[size_t(i)*12+3]);
            if(owner<ownerCount)sheetPixels[size_t(owner)*4]=1.f;
        }
        std::copy_n(nodes,size_t(nodeCount)*8,sheetPixels.data()+size_t(ownerCount)*4);
        std::copy_n(planes,size_t(sheetCount)*12,sheetPixels.data()+planeOffset*4);
        std::copy_n(edges,size_t(edgeCount)*4,sheetPixels.data()+edgeOffset*4);
        sheetLayout[0]=float(ownerCount);sheetLayout[1]=float(nodeCount);
        sheetLayout[2]=float(planeOffset);sheetLayout[3]=float(edgeOffset);
        sheetWidth=width;sheetHeight=height;
    } catch(const std::bad_alloc&){sheetPixels.clear();}
}
static void uploadSheetAtlas(){
    if(!sheetUploadPending)return;
    auto* manager=MRenderer::theRenderer()->getTextureManager();
    if(!manager)return;
    sheetUploadPending=false;
    if(sheetTexture){
        MTextureDescription previous;sheetTexture->textureDescription(previous);
        if(previous.fWidth!=sheetWidth || previous.fHeight!=sheetHeight){
            manager->releaseTexture(sheetTexture);sheetTexture=nullptr;
        }
    }
    if(sheetWidth && sheetHeight){
        MTextureDescription d;d.setToDefault2DTexture();
        d.fWidth=sheetWidth;d.fHeight=sheetHeight;d.fFormat=kR32G32B32A32_FLOAT;
        d.fBytesPerRow=sheetWidth*4*sizeof(float);d.fBytesPerSlice=sheetHeight*d.fBytesPerRow;
        if(sheetTexture && !sheetTexture->update(sheetPixels.data(),false,d.fBytesPerRow)){
            manager->releaseTexture(sheetTexture);sheetTexture=nullptr;
        }
        if(!sheetTexture)sheetTexture=manager->acquireTexture(
            (std::string("ReaPencilSheetOcclusion_")+std::to_string(++sheetRevision)).c_str(),d,sheetPixels.data(),false);
    }
    std::vector<float>().swap(sheetPixels);
}
static void uploadScopes(){
    auto manager=MRenderer::theRenderer()->getTextureManager();
    for(auto& pair:scopes){auto& scope=pair.second;if(scope.uploaded==scope.revision)continue;
        if(!scope.restrictive){scope.uploaded=scope.revision;continue;}
        MTextureDescription description;description.setToDefault2DTexture();
        description.fWidth=std::min<unsigned>(4096,unsigned(scope.values.size()));
        if(!description.fWidth)continue;
        description.fHeight=(unsigned(scope.values.size())+description.fWidth-1)/description.fWidth;
        description.fFormat=kR32_FLOAT;description.fBytesPerRow=description.fWidth*sizeof(float);
        description.fBytesPerSlice=description.fBytesPerRow*description.fHeight;
        std::vector<float> pixels=scope.values;pixels.resize(description.fWidth*description.fHeight,0);
        if(scope.texture){MTextureDescription previous;scope.texture->textureDescription(previous);
            if(previous.fWidth!=description.fWidth || previous.fHeight!=description.fHeight){manager->releaseTexture(scope.texture);scope.texture=nullptr;}}
        if(scope.texture){if(!scope.texture->update(pixels.data(),false,description.fBytesPerRow))throw std::runtime_error("Scope texture update failed");}
        else scope.texture=manager->acquireTexture((std::string("ReaPencil_scope_")+pair.first+"_"+std::to_string(scope.revision)).c_str(),description,pixels.data(),false);
        if(!scope.texture)throw std::runtime_error("Scope texture allocation failed");
        scope.uploaded=scope.revision;
    }
}
static size_t passBegin=0;
static bool gRetainedDirty=true;
static std::string gActiveOverridePanel;
static uint64_t gDrawFrameId=0;
static uint64_t gCachedPreDrawFrame=~0ull;
static std::string gCachedPreDrawDest;
static const MRenderTarget* gCachedDepthTarget=nullptr;
static int gCachedDepthSamples=1;
static bool gCachedHasDepth=false;
static float gCachedViewportOrigin[2]={0.f,0.f};
static float gCachedEyeVec[4]={0.f,0.f,1.f,1.f};
static bool gCachedHasEye=false;
static MMatrix gCachedPlaneMatrix;
extern "C" __declspec(dllexport) void rt_set_dirty(int dirty){gRetainedDirty=dirty!=0;}
extern "C" __declspec(dllexport) void rt_set_override_panel(const char* panel){gActiveOverridePanel=panel?panel:"";}
struct SavedState {const MBlendState* blend;const MRasterizerState* raster;const MDepthStencilState* depth;};
static thread_local std::vector<SavedState> stateStack;
static const MBlendState* lineBlend=nullptr;
static const MBlendState* alphaDepthBlend=nullptr;
static const MDepthStencilState* alphaDepthWrite=nullptr;
static const MRasterizerState* lineRaster=nullptr;
static const MDepthStencilState* lineDepth=nullptr;
static const MDepthStencilState* lineDepthManual=nullptr;
static void preDrawCore(MDrawContext& context,MShaderInstance* shader){
    MString destination;auto destinationKind=context.renderingDestination(destination);
    const char* destChars=destination.asChar();
    ++drawDestinations[std::to_string(int(destinationKind))+":"+destChars];
    if(gCachedPreDrawFrame!=gDrawFrameId || gCachedPreDrawDest!=destChars){
        gCachedPreDrawFrame=gDrawFrameId;
        gCachedPreDrawDest=destChars;
        gCachedDepthTarget=context.getCurrentDepthRenderTarget();
        gCachedDepthSamples=1;
        gCachedHasDepth=false;
        if(gCachedDepthTarget){
            MRenderTargetDescription description;gCachedDepthTarget->targetDescription(description);
            gCachedDepthSamples=int(description.multiSampleCount());
            if(gCachedDepthSamples<=1 || allowMSAADepth)gCachedHasDepth=true;
        }
        int x,y,w,h;context.getViewportDimensions(x,y,w,h);
        gCachedViewportOrigin[0]=float(x);gCachedViewportOrigin[1]=float(y);
        auto projection=context.getMatrix(MFrameContext::kProjectionMtx);
        bool ortho=projection(3,3)>.5;
        auto eye=context.getTuple(ortho?MFrameContext::kViewDirection:MFrameContext::kViewPosition);
        gCachedHasEye=eye.length()>=3;
        if(gCachedHasEye){
            gCachedEyeVec[0]=float(ortho?-eye[0]:eye[0]);
            gCachedEyeVec[1]=float(ortho?-eye[1]:eye[1]);
            gCachedEyeVec[2]=float(ortho?-eye[2]:eye[2]);
            gCachedEyeVec[3]=ortho?0.f:1.f;
        }
        gCachedPlaneMatrix=context.getMatrix(MFrameContext::kViewProjMtx).inverse().transpose();
    }
    auto scope=scopes.find(destChars);if(scope==scopes.end())scope=scopes.find("__all__");
    bool scoped=scope!=scopes.end() && scope->second.restrictive && scope->second.texture;
    shader->setParameter("scopeEnabled",scoped);
    if(scoped){MTextureAssignment assignment;assignment.texture=scope->second.texture;shader->setParameter("scopeTexture",assignment);}
    bool hasDepth=false;depthStatus=0;
    if(gCachedDepthTarget){
        if(gCachedHasDepth){
            MRenderTargetAssignment assignment;assignment.target=const_cast<MRenderTarget*>(gCachedDepthTarget);
            hasDepth=bool(shader->setParameter("sceneDepthTexture",assignment));depthStatus=hasDepth?(gCachedDepthSamples>1?4:1):3;
        }else depthStatus=2;
    }
    shader->setParameter("sceneDepthSamples",gCachedDepthSamples);shader->setParameter("hasSceneDepth",hasDepth);shader->setParameter("checkCenterDepth",checkCenterDepth);
    static const float noSheets[4]={};
    unsigned display=context.getDisplayStyle();
    bool solid=(display&(MFrameContext::kGouraudShaded|MFrameContext::kFlatShaded)) &&
        !(display&(MFrameContext::kXray|MFrameContext::kBoundingBox|MFrameContext::kBackfaceCulling|MFrameContext::kShadeActiveOnly));
    bool useSheets=sheetTexture && hasDepth && checkCenterDepth && gCachedHasEye && solid;
    if(useSheets){MTextureAssignment a;a.texture=sheetTexture;useSheets=bool(shader->setParameter("sheetAtlasTexture",a));}
    shader->setParameter("sheetAtlasLayout",useSheets?sheetLayout:noSheets);
    shader->setParameter("viewportOrigin",gCachedViewportOrigin);
    if(gCachedHasEye)shader->setParameter("eyeVector",gCachedEyeVec);
    shader->setParameter("planeMatrix",gCachedPlaneMatrix);
    bool alphaShader=bool(shader->setParameter("alphaDepthOnly",alphaDepthPhase==1));
    shader->updateParameters(context);
    auto manager=context.getStateManager();if(!manager)return;
    stateStack.push_back({manager->getBlendState(),manager->getRasterizerState(),manager->getDepthStencilState()});
    if(!lineBlend){
        MBlendStateDesc blend;blend.targetBlends[0].blendEnable=true;
        blend.targetBlends[0].sourceBlend=MBlendState::kSourceAlpha;
        blend.targetBlends[0].destinationBlend=MBlendState::kInvSourceAlpha;
        lineBlend=MStateManager::acquireBlendState(blend);
        blend.targetBlends[0].targetWriteMask=MBlendState::kNoChannels;alphaDepthBlend=MStateManager::acquireBlendState(blend);
        MRasterizerStateDesc raster;raster.cullMode=MRasterizerState::kCullNone;raster.depthBias=0;raster.slopeScaledDepthBias=0;
        lineRaster=MStateManager::acquireRasterizerState(raster);
        MDepthStencilStateDesc depth;depth.depthEnable=true;depth.depthWriteEnable=false;depth.depthFunc=MStateManager::kCompareLessEqual;
        lineDepth=MStateManager::acquireDepthStencilState(depth);
        depth.depthWriteEnable=true;alphaDepthWrite=MStateManager::acquireDepthStencilState(depth);depth.depthWriteEnable=false;
        depth.depthFunc=MStateManager::kCompareAlways;
        lineDepthManual=MStateManager::acquireDepthStencilState(depth);
    }
    const MDepthStencilState* chosenDepth = (alphaDepthPhase==2)
        ? lineDepth
        : (alphaDepthPhase==1 ? (alphaShader?alphaDepthWrite:lineDepth) : (checkCenterDepth && hasDepth?lineDepthManual:lineDepth));
    manager->setBlendState(alphaDepthPhase!=0?alphaDepthBlend:lineBlend);manager->setRasterizerState(lineRaster);manager->setDepthStencilState(chosenDepth);
}
static void postDrawCore(MDrawContext& context){
    auto manager=context.getStateManager();if(!manager||stateStack.empty())return;
    auto old=stateStack.back();stateStack.pop_back();
    manager->setBlendState(old.blend);manager->setRasterizerState(old.raster);manager->setDepthStencilState(old.depth);
    MStateManager::releaseBlendState(old.blend);MStateManager::releaseRasterizerState(old.raster);MStateManager::releaseDepthStencilState(old.depth);
}
static void preDraw(MDrawContext& context,const MRenderItemList&,MShaderInstance* shader){
    preDrawCore(context,shader);
}
static void postDraw(MDrawContext& context,const MRenderItemList&,MShaderInstance*){
    postDrawCore(context);
}
extern "C" __declspec(dllexport) int rt_view_projection(double* p,int* w,int* h){
    for(int r=0;r<4;r++)for(int c=0;c<4;c++)p[r*4+c]=vp(r,c);*w=vw;*h=vh;return vw>0;
}
extern "C" __declspec(dllexport) void rt_effect(const char* path){effect=path;}
extern "C" __declspec(dllexport) void rt_mode(int value){retainedMode=value!=0;}
extern "C" __declspec(dllexport) void rt_begin(){groups.clear();passBegin=0;legacyPending=std::make_shared<LegacyFrame>();}
extern "C" __declspec(dllexport) int rt_add(const double* p,unsigned n,float width,const float* color,int hidden,const float* hiddenColor,int dashed){
    if(!legacyPending||!p||!color||!hiddenColor||n>2097152||n%2)return 0;
    try{legacyPending->emplace_back(p,n,width,color,hidden!=0,hiddenColor,dashed!=0);return 1;}
    catch(...){legacyPending.reset();return 0;}
}
extern "C" __declspec(dllexport) unsigned rt_group_count(){return unsigned(groups.size());}
extern "C" __declspec(dllexport) void rt_reuse(unsigned first,unsigned count){
    for(size_t i=0;i<count;++i){
        const size_t prior=size_t(first)+i;
        groups.push_back(prior<submittedGroups.size()?submittedGroups[prior]:nullptr);
    }
    passBegin=groups.size();
}
extern "C" __declspec(dllexport) void rt_begin_pass(){passBegin=groups.size();}
extern "C" __declspec(dllexport) void rt_style(unsigned id,float width,const float* color){
    if(styles.size()<=id)styles.resize(size_t(id)+1);activeStyle=id;
    auto& s=styles[id];
    if(s.width!=width){++profileBoundsVersion;s.width=width;++styleVersion;}
    if(s.color[0]!=color[0]||s.color[1]!=color[1]||s.color[2]!=color[2]||s.color[3]!=1.f){
        for(int k=0;k<3;k++)s.color[k]=color[k];s.color[3]=1.f;++styleVersion;
    }
}
extern "C" __declspec(dllexport) void rt_style_surface(unsigned id,int enabled){if(styles.size()<=id)styles.resize(size_t(id)+1);styles[id].surface=enabled!=0;}
extern "C" __declspec(dllexport) void rt_surface_neighbors(const double* points,unsigned count){
    auto& g=*groups.at(lastGroup);for(size_t i=0;i<size_t(count)*6;i++)g.neighbors[lastStart*3+i]=float(points[i]);
}
extern "C" __declspec(dllexport) void rt_style_depth(unsigned id,const float* parameters){
    if(styles.size()<=id)styles.resize(size_t(id)+1);
    auto& d=styles[id].depth;
    if(std::memcmp(d,parameters,4*sizeof(float))){for(int k=0;k<4;k++)d[k]=parameters[k];++styleVersion;}
}
extern "C" __declspec(dllexport) void rt_style_alpha_depth(unsigned id,const float* parameters){
    if(styles.size()<=id)styles.resize(size_t(id)+1);
    auto& d=styles[id].alphaDepth;
    if(std::memcmp(d,parameters,4*sizeof(float))){for(int k=0;k<4;k++)d[k]=parameters[k];++styleVersion;}
}
extern "C" __declspec(dllexport) int rt_add_retained(const double* points,const float* normals,unsigned count,float width,const float* color){
    if(!count)return 1;
    try {
        size_t target=groups.size();
        for(size_t j=passBegin;j<groups.size();j++){
            auto& candidate=*groups[j];
            if(candidate.alpha<0 && candidate.style==activeStyle && candidate.positions.size()/6+count<=1048576){target=j;break;}
        }
        if(target==groups.size()){
            auto fresh=std::make_shared<Group>();
            fresh->style=activeStyle;fresh->width=width;
            for(int k=0;k<3;k++)fresh->color[k]=color[k];fresh->color[3]=1;
            groups.push_back(std::move(fresh));
        }
        auto& g=*groups[target];size_t start=g.positions.size()/3;lastGroup=target;lastStart=start;
        g.positions.resize((start+size_t(count)*2)*3);g.a.resize((start+size_t(count)*2)*4);if(styles[activeStyle].surface)g.neighbors.resize(g.positions.size());
        double low[3]={points[0],points[1],points[2]},high[3]={points[0],points[1],points[2]};
        for(size_t i=0;i<size_t(count)*2;i++)for(int k=0;k<3;k++){
            double p=points[i*3+k];g.positions[(start+i)*3+k]=float(p);low[k]=std::min(low[k],p);high[k]=std::max(high[k],p);
        }
        std::memcpy(g.a.data()+start*4,normals,size_t(count)*8*sizeof(float));
        g.box.expand(MPoint(low[0],low[1],low[2]));g.box.expand(MPoint(high[0],high[1],high[2]));
        return 1;
    }catch(...){groups.clear();return 0;}
}
extern "C" __declspec(dllexport) int rt_add_alpha(const double* points,const float* uv,unsigned count,int mask,unsigned objectId){
 if(mask<0||size_t(mask)>=alphaMasks.size()||!count||!points||!uv||count>1048576)return 0;
 try{groups.push_back(std::make_shared<Group>());auto& g=*groups.back();g.alpha=mask;g.style=activeStyle;g.width=styles[activeStyle].width;std::copy_n(styles[activeStyle].color,4,g.color);
  size_t n=size_t(count)*3;g.positions.resize(n*3);g.a.resize(n*4);
  double lo[3]={points[0],points[1],points[2]},hi[3]={points[0],points[1],points[2]};
  for(size_t i=0;i<n;i++){for(int k=0;k<3;k++){double p=points[i*3+k];g.positions[i*3+k]=float(p);lo[k]=std::min(lo[k],p);hi[k]=std::max(hi[k],p);}g.a[i*4]=uv[i*2];g.a[i*4+1]=uv[i*2+1];g.a[i*4+2]=float(objectId);g.a[i*4+3]=1;}
  g.box.expand(MPoint(lo[0],lo[1],lo[2]));g.box.expand(MPoint(hi[0],hi[1],hi[2]));passBegin=groups.size();return 1;
 }catch(...){return 0;}
}
extern "C" __declspec(dllexport) int rt_add_alpha_depth(const double* p,const float* uv,unsigned count,int mask,unsigned id){
 if(!rt_add_alpha(p,uv,count,mask,id))return 0;auto& g=*groups.back();for(size_t i=3;i<g.a.size();i+=4)g.a[i]=0;return 1;
}
extern "C" __declspec(dllexport) void rt_end(){submittedGroups=groups;legacyCurrent=legacyPending;legacyPending.reset();++version;}
struct DirectStream {
    std::string glslName;
    int dim=3;
    MVertexBuffer* vb=nullptr;
};
struct GPUGroup {
    std::vector<std::pair<MString,MVertexBuffer*>> streams;
    std::vector<DirectStream> directStreams;
    std::vector<std::unique_ptr<MVertexBuffer>> vertices;
    std::unique_ptr<MIndexBuffer> indices;
    std::shared_ptr<MShaderInstance> shaderOwner;
    MShaderInstance* shader=nullptr;
    std::atomic<bool> coordinatesDirty{false};ProfileData profile;std::vector<float> profileValues;size_t slowCount=0;MVertexBuffer* profileBuffer=nullptr;
    int alpha=-1;unsigned style=0,count=0,revision=0;MBoundingBox box;
    ~GPUGroup()=default;
};
struct CachedShader {std::shared_ptr<MShaderInstance> shader;unsigned style=0;int alpha=-1;unsigned styleRev=~0u;};
static std::unordered_map<std::string,CachedShader> shaderCache;
static std::shared_ptr<MShaderInstance> acquireGroupShader(const MShaderManager* manager,const Group& g){
    const auto& s=styles[g.style];
    std::string fx=mapEffect((g.alpha>=0?alphaEffect:(s.surface?(s.profiled?surfaceProfileEffect:surfaceEffect):(s.profiled?profileEffect:((s.brushParams[0]>0||s.patternParams[0]>0)?brushEffect:effect)))),s);
    std::string key=fx+"|"+std::to_string(g.style)+"|"+std::to_string(g.alpha);
    auto it=shaderCache.find(key);
    if(it!=shaderCache.end() && it->second.shader){
        auto& entry=it->second;
        if(entry.styleRev!=styleVersion){
            profileUniforms(entry.shader.get(),styles[g.style]);brushUniforms(entry.shader.get(),styles[g.style]);mapUniforms(entry.shader.get(),styles[g.style]);
            entry.shader->setParameter("lineColor",styles[g.style].color);entry.shader->setParameter("lineWidth",styles[g.style].width);
            entry.shader->setParameter("widthDepthReduction",styles[g.style].depth);entry.shader->setParameter("alphaDepthReduction",styles[g.style].alphaDepth);
            if(g.alpha>=0){MTextureAssignment a;a.texture=alphaMasks[g.alpha].texture;entry.shader->setParameter("alphaTexture",a);entry.shader->setParameter("lineOpacity",styles[g.style].brushOpacity);}
            entry.styleRev=styleVersion;
        }
        return entry.shader;
    }
    auto* raw=manager->getEffectsFileShader(fx.c_str(),"Main",nullptr,0,true,preDraw,postDraw);
    if(!raw)throw std::runtime_error("Line shader allocation failed");
    std::shared_ptr<MShaderInstance> shader(raw,[](MShaderInstance* p){
        if(!p)return;
        auto* r=MRenderer::theRenderer();
        if(!r)return;
        auto* sm=r->getShaderManager();
        if(sm)sm->releaseShader(p);
    });
    profileUniforms(raw,styles[g.style]);brushUniforms(raw,styles[g.style]);mapUniforms(raw,styles[g.style]);
    raw->setParameter("lineColor",styles[g.style].color);raw->setParameter("lineWidth",styles[g.style].width);
    raw->setParameter("widthDepthReduction",styles[g.style].depth);raw->setParameter("alphaDepthReduction",styles[g.style].alphaDepth);
    if(g.alpha>=0){MTextureAssignment a;a.texture=alphaMasks[g.alpha].texture;raw->setParameter("alphaTexture",a);raw->setParameter("lineOpacity",styles[g.style].brushOpacity);}
    shaderCache[key]={shader,g.style,g.alpha,styleVersion};
    return shader;
}
struct GPUFrame {
    unsigned revision=~0u,styleRevision=~0u;
    std::vector<std::shared_ptr<GPUGroup>> groups;
};
static std::shared_ptr<GPUFrame> frameCache;
static MObjectHandle displayOwner;
static std::string coordinateDebug;
extern "C" __declspec(dllexport) const char* rt_profile_debug(){return coordinateDebug.c_str();}
static MMatrix profileView,profileProjection;static unsigned profileRevision=~0u;static int profileW=0,profileH=0;static unsigned profileBoundsStamp=~0u;
static bool profileVisibleBox(const MBoundingBox& box,const MMatrix& clip,const double* eye,float width){
    auto low=box.min(),high=box.max();double lo[3]={low.x,low.y,low.z},hi[3]={high.x,high.y,high.z};
    for(int k=0;k<3;k++){double guard=2e-6*std::max({1.,std::abs(lo[k]),std::abs(hi[k]),std::abs(eye[k])});lo[k]-=guard;hi[k]+=guard;}
    double mx=1+(std::max(0.f,width)+2.)/std::max(vw,1),my=1+(std::max(0.f,width)+2.)/std::max(vh,1);unsigned outside=63;
    for(int i=0;i<8;i++){auto q=MPoint(i&1?hi[0]:lo[0],i&2?hi[1]:lo[1],i&4?hi[2]:lo[2])*clip;
        double epsilon=1e-6*std::max({1.,std::abs(q.x),std::abs(q.y),std::abs(q.z),std::abs(q.w)});if(!std::isfinite(epsilon))return true;
        unsigned bad=0;if(q.w*mx+q.x< -epsilon)bad|=1;if(q.w*mx-q.x< -epsilon)bad|=2;if(q.w*my+q.y< -epsilon)bad|=4;if(q.w*my-q.y< -epsilon)bad|=8;if(q.w+q.z< -epsilon)bad|=16;if(q.w-q.z< -epsilon)bad|=32;outside&=bad;if(!outside)return true;
    }return false;
}
template<class Function> static void profileParallel(size_t count,Function function){
    std::atomic<size_t> next{0};std::atomic<bool> failed{false};std::exception_ptr error;std::mutex mutex;
    auto worker=[&](){try{while(!failed){size_t i=next.fetch_add(1);if(i>=count)break;function(i);}}catch(...){std::lock_guard<std::mutex> lock(mutex);error=std::current_exception();failed=true;}};
    unsigned threads=std::min<unsigned>(8,unsigned(count));std::vector<std::thread> workers;workers.reserve(threads);
    try{for(unsigned k=1;k<threads;k++)workers.emplace_back(worker);}catch(...){failed=true;for(auto& t:workers)t.join();throw;}
    worker();for(auto& t:workers)t.join();if(error)std::rethrow_exception(error);
}
static void updateCoordinates(const MFrameContext& context){
    using Clock=std::chrono::steady_clock;auto begin=Clock::now();
    auto cameraWorld=context.getCurrentCameraPath().inclusiveMatrix();auto view=cameraWorld.inverse(),projection=context.getMatrix(MFrameContext::kProjectionMtx);
    if(profileRevision==version&&profileBoundsStamp==profileBoundsVersion&&profileView==view&&profileProjection==projection&&profileW==vw&&profileH==vh)return;
    size_t count=0;for(auto& g:frameCache->groups)count+=g->slowCount;
    if(!count){profileView=view;profileProjection=projection;profileW=vw;profileH=vh;profileRevision=version;profileBoundsStamp=profileBoundsVersion;coordinateDebug="GPU independent strokes";return;}
    if(!profileCoordinates)throw std::runtime_error("CPU stroke coordinate library unavailable");
    double matrix[4][4];for(int r=0;r<4;r++)for(int c=0;c<4;c++)matrix[r][c]=view(r,c);
    auto position=MPoint(0,0,0)*cameraWorld;auto direction=MVector(0,0,1)*cameraWorld;
    double eye[3]={position.x,position.y,position.z},ray[3]={direction.x,direction.y,direction.z};
    bool ortho=projection(3,3)>.5;double focal=projection(0,0)*vw*.5,span=2/projection(0,0);
    struct Chunk {GPUGroup* group;size_t first,count,partition;std::vector<double> points,world,angles;std::vector<int64_t> keys,ids;std::vector<std::pair<GPUGroup*,size_t>> scatter;};
    struct Work {std::vector<size_t> chunks;size_t visible=0;MBoundingBox box;float width=0;bool active=true;};
    std::vector<Chunk> chunks;std::vector<Work> work;std::unordered_map<uint64_t,size_t> partitions;
    for(auto& block:frameCache->groups){auto& g=*block;if(!g.slowCount)continue;
        for(auto r:g.profile.ranges){if(!r.slow)continue;uint64_t key=(uint64_t(r.owner)<<32)|g.style;auto found=partitions.find(key);size_t index;
            if(found==partitions.end()){index=work.size();partitions.emplace(key,index);work.emplace_back();}else index=found->second;
            work[index].box.expand(g.box.min());work[index].box.expand(g.box.max());work[index].width=styles[g.style].width;
            for(size_t offset=0;offset<r.count;offset+=32768){work[index].chunks.push_back(chunks.size());chunks.emplace_back();auto& chunk=chunks.back();chunk.group=&g;chunk.partition=index;chunk.first=r.first+offset;chunk.count=std::min<size_t>(32768,r.count-offset);}
        }
    }
    size_t activeTasks=0;auto clip=view*projection;for(auto& task:work){task.active=!profileFrustum||profileVisibleBox(task.box,clip,eye,task.width);activeTasks+=task.active;}
    // Bound independent classification chunks so a single large mesh cannot
    // serialize camera updates. Reassemble complete key partitions for tracing.
    profileParallel(chunks.size(),[&](size_t index){auto& range=chunks[index];if(!work[range.partition].active)return;auto& g=*range.group;auto& p=g.profile;auto& style=styles[g.style];
        auto& points=range.points;auto& world=range.world;auto& angles=range.angles;auto& keys=range.keys;auto& ids=range.ids;auto& scatter=range.scatter;
        size_t reserve=std::min<size_t>(range.count,4096);points.reserve(reserve*6);world.reserve(reserve*6);angles.reserve(reserve*3);keys.reserve(reserve*4);ids.reserve(reserve*2);scatter.reserve(reserve);
            for(size_t i=range.first;i<range.first+range.count;i++){if(p.flags[i]&(512|1024))continue;auto v=p.world.data()+i*6;auto q=p.normals.data()+i*8;
                double sx=ortho?ray[0]:eye[0]-v[0],sy=ortho?ray[1]:eye[1]-v[1],sz=ortho?ray[2]:eye[2]-v[2];
                bool f0=q[0]*sx+q[1]*sy+q[2]*sz>0,f1=q[4]*sx+q[5]*sy+q[6]*sz>0;
                if((int(q[3]+.5f)&1)&&f0==f1)continue;
                double p0[6];for(int e=0;e<2;e++)for(int k=0;k<3;k++)p0[e*3+k]=v[e*3]*matrix[0][k]+v[e*3+1]*matrix[1][k]+v[e*3+2]*matrix[2][k]+matrix[3][k];
                if(p0[2]>=-1e-10||p0[5]>=-1e-10)continue;p0[2]=-p0[2];p0[5]=-p0[5];
                int64_t bits=(p.flags[i]&255)|(style.outline&&f0!=f1?4:0);
                points.insert(points.end(),p0,p0+6);world.insert(world.end(),v,v+6);
                keys.insert(keys.end(),{int64_t(int(q[3]+.5f)>>1),int64_t(g.style),0,bits});ids.insert(ids.end(),p.ids.begin()+i*2,p.ids.begin()+i*2+2);
                angles.insert(angles.end(),style.angles,style.angles+3);scatter.emplace_back(&g,i);
            }
    });
    auto classified=Clock::now();
    profileParallel(work.size(),[&](size_t index){auto& task=work[index];size_t n=0;for(auto ci:task.chunks)n+=chunks[ci].scatter.size();task.visible=n;if(!n)return;
        std::vector<double> points,world,angles;std::vector<int64_t> keys,ids;std::vector<std::pair<GPUGroup*,size_t>> scatter;
        points.reserve(n*6);world.reserve(n*6);angles.reserve(n*3);keys.reserve(n*4);ids.reserve(n*2);scatter.reserve(n);
        for(auto ci:task.chunks){auto& c=chunks[ci];points.insert(points.end(),c.points.begin(),c.points.end());world.insert(world.end(),c.world.begin(),c.world.end());angles.insert(angles.end(),c.angles.begin(),c.angles.end());keys.insert(keys.end(),c.keys.begin(),c.keys.end());ids.insert(ids.end(),c.ids.begin(),c.ids.end());scatter.insert(scatter.end(),c.scatter.begin(),c.scatter.end());}
        std::vector<double> u(n*2);if(profileCoordinates(points.data(),world.data(),keys.data(),ids.data(),angles.data(),int64_t(n),vw,vh,ortho,span,focal,u.data()))throw std::runtime_error("Stroke tracing failed");
        for(size_t i=0;i<n;i++){auto item=scatter[i];auto& values=item.first->profileValues;values[item.second*2]=float(u[i*2]);values[item.second*2+1]=float(u[i*2+1]);}
        for(auto ci:task.chunks)chunks[ci].group->coordinatesDirty=true;
    });
    auto traced=Clock::now();
    for(auto& g:frameCache->groups)if(g->profileBuffer&&g->coordinatesDirty.exchange(false)){auto& values=g->profileValues;auto data=g->profileBuffer->acquire(values.size(),true);if(!data)throw std::runtime_error("Stroke coordinate buffer unavailable");std::memcpy(data,values.data(),values.size()*sizeof(float));g->profileBuffer->commit(data);}
    size_t visible=0;for(auto& task:work)visible+=task.visible;
    std::ostringstream log;log<<"count="<<count<<" visible="<<visible<<" chunks="<<chunks.size()<<" partitions="<<work.size()<<" active="<<activeTasks<<" classify_ms="<<std::chrono::duration<double,std::milli>(classified-begin).count()<<" trace_ms="<<std::chrono::duration<double,std::milli>(traced-classified).count()<<" upload_ms="<<std::chrono::duration<double,std::milli>(Clock::now()-traced).count();coordinateDebug=log.str();
    profileView=view;profileProjection=projection;profileW=vw;profileH=vh;profileRevision=version;profileBoundsStamp=profileBoundsVersion;
}

// Minimal OpenGL Core Profile function loader for direct MUserRenderOperation line draw pass
// (completely independent of Maya VP2 Show > Locators exclusion filter).
struct RetainedGlProcs {
    bool tried=false, loaded=false;
    void (APIENTRY* genVertexArrays)(GLsizei, GLuint*)=nullptr;
    void (APIENTRY* deleteVertexArrays)(GLsizei, const GLuint*)=nullptr;
    void (APIENTRY* bindVertexArray)(GLuint)=nullptr;
    void (APIENTRY* bindBuffer)(GLenum, GLuint)=nullptr;
    void (APIENTRY* enableVertexAttribArray)(GLuint)=nullptr;
    void (APIENTRY* disableVertexAttribArray)(GLuint)=nullptr;
    void (APIENTRY* vertexAttribPointer)(GLuint, GLint, GLenum, GLboolean, GLsizei, const void*)=nullptr;
    GLint (APIENTRY* getAttribLocation)(GLuint, const char*)=nullptr;
    void (APIENTRY* getProgramiv)(GLuint, GLenum, GLint*)=nullptr;
    void (APIENTRY* getActiveAttrib)(GLuint, GLuint, GLsizei, GLsizei*, GLint*, GLenum*, char*)=nullptr;
    GLint (APIENTRY* getUniformLocation)(GLuint, const char*)=nullptr;
    void (APIENTRY* uniformMatrix4fv)(GLint, GLsizei, GLboolean, const GLfloat*)=nullptr;
    void (APIENTRY* uniform2f)(GLint, GLfloat, GLfloat)=nullptr;
    bool ensure(){
        if(tried)return loaded;
        tried=true;
        auto load=[](const char* name)->void*{
            void* p=reinterpret_cast<void*>(wglGetProcAddress(name));
            if(!p){HMODULE gl=GetModuleHandleA("opengl32.dll");if(gl)p=reinterpret_cast<void*>(GetProcAddress(gl,name));}
            return p;
        };
        genVertexArrays=reinterpret_cast<decltype(genVertexArrays)>(load("glGenVertexArrays"));
        deleteVertexArrays=reinterpret_cast<decltype(deleteVertexArrays)>(load("glDeleteVertexArrays"));
        bindVertexArray=reinterpret_cast<decltype(bindVertexArray)>(load("glBindVertexArray"));
        bindBuffer=reinterpret_cast<decltype(bindBuffer)>(load("glBindBuffer"));
        enableVertexAttribArray=reinterpret_cast<decltype(enableVertexAttribArray)>(load("glEnableVertexAttribArray"));
        disableVertexAttribArray=reinterpret_cast<decltype(disableVertexAttribArray)>(load("glDisableVertexAttribArray"));
        vertexAttribPointer=reinterpret_cast<decltype(vertexAttribPointer)>(load("glVertexAttribPointer"));
        getAttribLocation=reinterpret_cast<decltype(getAttribLocation)>(load("glGetAttribLocation"));
        getProgramiv=reinterpret_cast<decltype(getProgramiv)>(load("glGetProgramiv"));
        getActiveAttrib=reinterpret_cast<decltype(getActiveAttrib)>(load("glGetActiveAttrib"));
        getUniformLocation=reinterpret_cast<decltype(getUniformLocation)>(load("glGetUniformLocation"));
        uniformMatrix4fv=reinterpret_cast<decltype(uniformMatrix4fv)>(load("glUniformMatrix4fv"));
        uniform2f=reinterpret_cast<decltype(uniform2f)>(load("glUniform2f"));
        loaded=(genVertexArrays&&deleteVertexArrays&&bindVertexArray&&bindBuffer&&
                enableVertexAttribArray&&disableVertexAttribArray&&vertexAttribPointer&&
                getAttribLocation&&getProgramiv&&getActiveAttrib&&getUniformLocation&&
                uniformMatrix4fv&&uniform2f);
        return loaded;
    }
};
static RetainedGlProcs gRetGl;
static GLuint gDirectDrawVao=0;
static bool gDirectDrawMode=false;

static MObjectHandle findRetainedHelperNode(){
    if(displayOwner.isValid()&&displayOwner.isAlive())return displayOwner;
    MStatus st;
    MItDag it(MItDag::kDepthFirst,MFn::kInvalid,&st);
    for(;st&&!it.isDone();it.next()){
        MObject obj=it.currentItem();
        if(!obj.hasFn(MFn::kPluginLocatorNode))continue;
        MFnDependencyNode fn(obj);
        if(fn.typeName()=="reaToonViewport"){
            displayOwner=MObjectHandle(obj);
            return displayOwner;
        }
    }
    return MObjectHandle();
}

static bool prepareRetainedFrameCore(const MFrameContext& context,const MObjectHandle& owner,bool& outLegacyFallback){
    outLegacyFallback=false;
    if(!owner.isValid()||!owner.isAlive())return false;
    ++gDrawFrameId;
    MStatus status;
    auto enabled=MFnDependencyNode(owner.object()).findPlug("linePreviewEnabled",true,&status).asBool();
    MString panel;context.renderingDestination(panel);int allowed=1;
    if(!gActiveOverridePanel.empty() && gActiveOverridePanel==panel.asChar()){
        allowed=1;
    }else{
        MGlobal::executePythonCommand(MString("import reatoon.preview_renderers as p; int(p.allowed('")+panel+"'))",allowed,false,false);
    }
    enabled=enabled&&allowed;
    if(!status||!enabled){
        if(displayOwner==owner)displayOwner=MObjectHandle();
        int anyActive=0;
        MGlobal::executePythonCommand("import reatoon.preview_renderers as p; int(p.any_active())",anyActive,false,false);
        if(!anyActive){
            frameCache.reset();
            groups.clear();submittedGroups.clear();
            legacyCurrent.reset();legacyPending.reset();
            gRetainedDirty=true;
            MGlobal::executePythonCommand("import reatoon.preview_renderers as p; p.schedule_release_gpu()",false,false);
        }
        return false;
    }
    int x,y;context.getViewportDimensions(x,y,vw,vh);vp=context.getMatrix(MFrameContext::kViewProjMtx);
    if(gRetainedDirty || !frameCache || !retainedMode){
        auto path=context.getCurrentCameraPath();MString destination;context.renderingDestination(destination);std::ostringstream code;
        code<<"import reatoon.retained_viewport as r; r.prepare('"<<path.fullPathName().asChar()<<"',"<<double(vw)/std::max(vh,1)<<","<<int(MRenderer::theRenderer()->drawAPI())<<",'"<<destination.asChar()<<"')";
        status=MGlobal::executePythonCommand(code.str().c_str(),false,false);
        if(!status){frameCache.reset();return false;}
        if(!retainedMode){frameCache.reset();outLegacyFallback=true;return false;}
    }
    uploadSheetAtlas();uploadScopes();uploadProfiles();uploadAlpha();uploadBrushMaps();
    auto manager=MRenderer::theRenderer()->getShaderManager();
    if(!frameCache || frameCache->revision!=version){
        auto next=std::make_shared<GPUFrame>();
        for(auto& slot:submittedGroups){
            if(!slot)throw std::runtime_error("Invalid retained group reuse");
            auto& g=*slot;
            if(g.uploaded){next->groups.push_back(g.uploaded);continue;}
            unsigned n=unsigned(g.positions.size()/3);if(!n)continue;
            auto shaderOwner=acquireGroupShader(manager,g);
            auto* shader=shaderOwner.get();
            auto block=std::make_shared<GPUGroup>();auto& gpu=*block;gpu.shaderOwner=std::move(shaderOwner);gpu.shader=shader;gpu.alpha=g.alpha;gpu.style=g.style;gpu.box=g.box;gpu.count=n;gpu.revision=version;gpu.profile=std::move(g.profile);gpu.slowCount=std::count_if(gpu.profile.flags.begin(),gpu.profile.flags.end(),[](int64_t f){return !(f&(512|1024));});
            MVertexBufferDescriptorList descriptors;shader->requiredVertexBuffers(descriptors);
            for(int i=0;i<descriptors.length();i++){
                MVertexBufferDescriptor descriptor;descriptors.getDescriptor(i,descriptor);
                bool mappedUV=descriptor.semanticName()=="TEXCOORD7";
                bool position=descriptor.semantic()==MGeometry::kPosition;
                bool coordinate=!position && descriptor.dimension()==1;
                bool neighbor=!position && descriptor.dimension()==3;
                std::vector<float> zero(coordinate?n:0,0);
                if(coordinate)for(size_t k=0;k<gpu.profile.flags.size();k++)if(gpu.profile.flags[k]&512){zero[k*2]=-1;zero[k*2+1]=float(styles[g.style].angles[0]);}
                if(coordinate)for(size_t k=0;k<gpu.profile.flags.size();k++)if(gpu.profile.flags[k]&1024){zero[k*2]=gpu.profile.fixed[k*2];zero[k*2+1]=gpu.profile.fixed[k*2+1];}
                if(coordinate)gpu.profileValues=zero;
                if(mappedUV && g.mapUV.empty())g.mapUV.resize(size_t(n)*4,0);
                const auto& values=mappedUV?g.mapUV:(coordinate?zero:(neighbor?g.neighbors:(position?g.positions:g.a)));
                auto buffer=std::make_unique<MVertexBuffer>(descriptor);
                auto data=buffer->acquire(n,true);if(!data)throw std::runtime_error("Vertex allocation failed");
                if(values.size()!=size_t(n)*descriptor.dimension())throw std::runtime_error("Shader stream dimension mismatch");
                std::memcpy(data,values.data(),values.size()*sizeof(float));buffer->commit(data);
                MString name=mappedUV?"mapUV":(coordinate?"strokeU":(neighbor?"inNeighbor":(position?"positions":"normalA")));
                std::string glslName=mappedUV?"mapUV":(coordinate?"strokeU":(neighbor?"inNeighbor":(position?"inPosition":"normalA")));
                if(coordinate)gpu.profileBuffer=buffer.get();
                gpu.streams.emplace_back(name,buffer.get());
                gpu.directStreams.push_back({glslName,int(descriptor.dimension()),buffer.get()});
                gpu.vertices.push_back(std::move(buffer));
            }
            auto ib=std::make_unique<MIndexBuffer>(MGeometry::kUnsignedInt32);
            auto ids=static_cast<unsigned*>(ib->acquire(n,true));if(!ids)throw std::runtime_error("Index allocation failed");
            for(unsigned i=0;i<n;i++)ids[i]=i;ib->commit(ids);
            gpu.indices=std::move(ib);g.uploaded=block;next->groups.push_back(std::move(block));
            std::vector<float>().swap(g.mapUV);std::vector<float>().swap(g.neighbors);std::vector<float>().swap(g.positions);std::vector<float>().swap(g.a);
        }
        next->revision=version;frameCache=std::move(next);groups.clear();
        MGlobal::executePythonCommand("import reatoon.viewport as v; v._retained_probe_ready=True",false,false);
    }
    updateCoordinates(context);
    if(frameCache && frameCache->styleRevision!=styleVersion){
        for(auto& kv:shaderCache){auto& entry=kv.second;if(!entry.shader||entry.style>=styles.size())continue;
            auto& s=styles[entry.style];auto* sh=entry.shader.get();
            profileUniforms(sh,s);brushUniforms(sh,s);mapUniforms(sh,s);
            sh->setParameter("lineColor",s.color);sh->setParameter("lineWidth",s.width);
            sh->setParameter("widthDepthReduction",s.depth);sh->setParameter("alphaDepthReduction",s.alphaDepth);
            if(entry.alpha>=0 && size_t(entry.alpha)<alphaMasks.size()){MTextureAssignment a;a.texture=alphaMasks[entry.alpha].texture;sh->setParameter("alphaTexture",a);sh->setParameter("lineOpacity",s.brushOpacity);}
            entry.styleRev=styleVersion;
        }
        frameCache->styleRevision=styleVersion;
    }
    return frameCache && !frameCache->groups.empty();
}

static GLint resolveDirectAttribLocation(GLuint prog,const std::string& target){
    GLint loc=gRetGl.getAttribLocation(prog,target.c_str());
    if(loc>=0)return loc;
    GLint count=0;
    gRetGl.getProgramiv(prog,0x8B89/*GL_ACTIVE_ATTRIBUTES*/,&count);
    std::string tLower=target;
    for(char& c:tLower)c=char(std::tolower(static_cast<unsigned char>(c)));
    for(GLint i=0;i<count;++i){
        char buf[256]={};GLsizei len=0;GLint sz=0;GLenum ty=0;
        gRetGl.getActiveAttrib(prog,static_cast<GLuint>(i),255,&len,&sz,&ty,buf);
        std::string nm(buf,len);
        std::string lnm=nm;
        for(char& c:lnm)c=char(std::tolower(static_cast<unsigned char>(c)));
        if(lnm.find(tLower)!=std::string::npos){
            GLint fl=gRetGl.getAttribLocation(prog,nm.c_str());
            if(fl>=0)return fl;
        }
    }
    return -1;
}

// Direct MUserRenderOperation draw pass for retained GPU pencil lines.
// Bypasses Maya VP2 Show > Locators exclusion completely while preserving all OGSFX line/brush/alpha/depth shaders!
// Returns: 1 = drew groups, 0 = nothing to draw, -1 = legacy/unsupported fallback needed.
extern "C" __declspec(dllexport) int rt_draw_retained_pass(void* drawContextPtr,int phase){
    if(!drawContextPtr)return -1;
    auto* renderer=MRenderer::theRenderer();
    if(!renderer || renderer->drawAPI()!=kOpenGLCoreProfile)return -1;
    if(!gRetGl.ensure())return -1;
    auto* ctx=static_cast<MDrawContext*>(drawContextPtr);
    if(ctx->getSelectionInfo())return 0;
    gDirectDrawMode=true;
    try{
        auto owner=findRetainedHelperNode();
        if(!owner.isValid()||!owner.isAlive())return 0;
        bool legacyFallback=false;
        if(!prepareRetainedFrameCore(*ctx,owner,legacyFallback)){
            return legacyFallback?-1:0;
        }
        int prevPhase=alphaDepthPhase;
        alphaDepthPhase=phase;

        MMatrix vpMtx=ctx->getMatrix(MFrameContext::kViewProjMtx);
        MMatrix viewMtx=ctx->getMatrix(MFrameContext::kViewMtx);
        float vpF[16],viewF[16];
        for(int r=0;r<4;++r)for(int c=0;c<4;++c){vpF[r*4+c]=float(vpMtx(r,c));viewF[r*4+c]=float(viewMtx(r,c));}
        int vx=0,vy=0,vpw=1,vph=1;
        ctx->getViewportDimensions(vx,vy,vpw,vph);

        if(!gDirectDrawVao)gRetGl.genVertexArrays(1,&gDirectDrawVao);
        GLint prevVao=0,prevArr=0,prevElem=0;
        glGetIntegerv(0x85B5/*GL_VERTEX_ARRAY_BINDING*/,&prevVao);
        glGetIntegerv(0x8894/*GL_ARRAY_BUFFER_BINDING*/,&prevArr);
        glGetIntegerv(0x8895/*GL_ELEMENT_ARRAY_BUFFER_BINDING*/,&prevElem);

        std::vector<GLint> enabledLocs;
        enabledLocs.reserve(8);
        for(auto& gPtr:frameCache->groups){
            if(!gPtr||!gPtr->shader||!gPtr->indices||gPtr->count==0)continue;
            auto& g=*gPtr;
            if(phase==1 && g.alpha<0)continue;
            if(!g.shader->bind(*ctx))continue;
            preDrawCore(*ctx,g.shader);
            if(g.shader->activatePass(*ctx,0)){
                GLint curProg=0;
                glGetIntegerv(0x8B8D/*GL_CURRENT_PROGRAM*/,&curProg);
                if(curProg>0){
                    GLuint prog=static_cast<GLuint>(curProg);
                    GLint locVP=gRetGl.getUniformLocation(prog,"viewProjection");
                    if(locVP>=0)gRetGl.uniformMatrix4fv(locVP,1,GL_FALSE,vpF);
                    GLint locWV=gRetGl.getUniformLocation(prog,"worldView");
                    if(locWV>=0)gRetGl.uniformMatrix4fv(locWV,1,GL_FALSE,viewF);
                    GLint locVS=gRetGl.getUniformLocation(prog,"viewportSize");
                    if(locVS>=0)gRetGl.uniform2f(locVS,float(vpw),float(vph));

                    gRetGl.bindVertexArray(gDirectDrawVao);
                    enabledLocs.clear();
                    bool hasPos=false;
                    for(const auto& st:g.directStreams){
                        if(!st.vb)continue;
                        const GLuint* vboPtr=static_cast<const GLuint*>(st.vb->resourceHandle());
                        if(!vboPtr||!*vboPtr)continue;
                        GLint loc=resolveDirectAttribLocation(prog,st.glslName);
                        if(loc<0)continue;
                        gRetGl.bindBuffer(0x8892/*GL_ARRAY_BUFFER*/,*vboPtr);
                        gRetGl.enableVertexAttribArray(static_cast<GLuint>(loc));
                        gRetGl.vertexAttribPointer(static_cast<GLuint>(loc),st.dim,GL_FLOAT,GL_FALSE,0,nullptr);
                        enabledLocs.push_back(loc);
                        if(st.glslName=="inPosition")hasPos=true;
                    }
                    const GLuint* iboPtr=static_cast<const GLuint*>(g.indices->resourceHandle());
                    if(hasPos && iboPtr && *iboPtr){
                        gRetGl.bindBuffer(0x8893/*GL_ELEMENT_ARRAY_BUFFER*/,*iboPtr);
                        glDrawElements(g.alpha>=0?GL_TRIANGLES:GL_LINES,static_cast<GLsizei>(g.count),GL_UNSIGNED_INT,nullptr);
                    }
                    for(GLint loc:enabledLocs)gRetGl.disableVertexAttribArray(static_cast<GLuint>(loc));
                }
            }
            postDrawCore(*ctx);
            g.shader->unbind(*ctx);
        }

        gRetGl.bindVertexArray(static_cast<GLuint>(prevVao));
        gRetGl.bindBuffer(0x8892/*GL_ARRAY_BUFFER*/,static_cast<GLuint>(prevArr));
        gRetGl.bindBuffer(0x8893/*GL_ELEMENT_ARRAY_BUFFER*/,static_cast<GLuint>(prevElem));
        alphaDepthPhase=prevPhase;
        return 1;
    }catch(const std::exception& e){
        coordinateDebug=e.what();
        return -1;
    }catch(...){
        coordinateDebug="Unknown native exception in rt_draw_retained_pass";
        return -1;
    }
}

class Draw:public MPxSubSceneOverride {
    MObjectHandle object;
    std::shared_ptr<GPUFrame> resources;
    std::vector<std::shared_ptr<GPUGroup>> boundGroups;
    std::unordered_map<std::string,std::shared_ptr<LegacyFrame>> fallbacks;
    void clear(MSubSceneContainer& container){
        container.clear();resources.reset();boundGroups.clear();
    }
    void failed(MSubSceneContainer& container){
        clear(container);frameCache.reset();groups.clear();submittedGroups.clear();fallbacks.clear();
        MGlobal::displayWarning("ReaPencil: retained GPU allocation/shader unavailable; switching to the legacy GPU viewport.");
        MGlobal::executePythonCommand("import reatoon.retained_viewport as r; r._device_error='Retained GPU allocation/shader unavailable'; r.vp.request_refresh()",false,false);
    }
public:
    explicit Draw(const MObject& obj):MPxSubSceneOverride(obj),object(obj){}
    static MPxSubSceneOverride* create(const MObject& obj){return new Draw(obj);}
    DrawAPI supportedDrawAPIs()const override{return DrawAPI(kOpenGL|kOpenGLCoreProfile|kDirectX11);}
    bool hasUIDrawables()const override{return true;}
    bool areUIDrawablesDirty()const override{return !fallbacks.empty();}
    bool enableUpdateForSelection()const override{return false;}
    void addUIDrawables(MUIDrawManager& draw,const MFrameContext& context)override{
        MString destination;context.renderingDestination(destination);auto found=fallbacks.find(destination.asChar());
        if(alphaDepthPhase==2)return;
        if(found==fallbacks.end() || !found->second)return;auto fallback=found->second;
        draw.beginDrawable(MUIDrawManager::kNonSelectable);
        bool hidden=false;for(auto& g:*fallback)hidden|=g.hidden;
        if(hidden){draw.beginDrawInXray();for(auto& g:*fallback)if(g.hidden){
            draw.setLineWidth(g.width);draw.setColor(g.hiddenColor);draw.setLineStyle(MUIDrawManager::kDashed);draw.mesh(MUIDrawManager::kLines,g.points);
        }draw.endDrawInXray();}
        for(auto& g:*fallback){draw.setLineWidth(g.width);draw.setColor(g.color);draw.setLineStyle(g.dashed?MUIDrawManager::kDashed:MUIDrawManager::kSolid);
            draw.setDepthPriority(MRenderItem::sDormantWireDepthPriority);draw.lineList(g.points,false);}
        draw.endDrawable();
    }
    bool requiresUpdate(const MSubSceneContainer&,const MFrameContext&)const override{return true;}
    void update(MSubSceneContainer& container,const MFrameContext& context)override{
        try{updateFrame(container,context);}catch(const std::exception& e){coordinateDebug=e.what();failed(container);}catch(...){coordinateDebug="Unknown native exception";failed(container);}
    }
    void updateFrame(MSubSceneContainer& container,const MFrameContext& context){
        if(context.getSelectionInfo())return;
        if(!object.isValid()||!object.isAlive())return;
        MString panel;context.renderingDestination(panel);
        // When ReaPencil Preview draws lines directly via MUserRenderOperation (rt_draw_retained_pass),
        // suppress subscene MRenderItems on that panel so Maya's MSceneRender never double-draws them.
        if(gDirectDrawMode && retainedMode && !gActiveOverridePanel.empty() && gActiveOverridePanel==panel.asChar()){
            auto iterator=container.getIterator();
            while(auto item=iterator->next())item->enable(false);
            iterator->destroy();
            fallbacks.clear();
            if(!displayOwner.isValid()||!displayOwner.isAlive())displayOwner=object;
            return;
        }
        if(!displayOwner.isValid()||!displayOwner.isAlive())displayOwner=object;
        if(displayOwner!=object){clear(container);fallbacks.clear();return;}
        bool legacyFallback=false;
        bool ready=prepareRetainedFrameCore(context,object,legacyFallback);
        if(legacyFallback){
            clear(container);fallbacks[panel.asChar()]=legacyCurrent;return;
        }
        if(!ready){
            auto iterator=container.getIterator();
            while(auto item=iterator->next())item->enable(false);
            iterator->destroy();
            fallbacks.clear();
            return;
        }
        fallbacks.clear();
        if(resources!=frameCache){
            resources=frameCache;
            size_t newCount=resources->groups.size();
            for(size_t j=newCount;j<boundGroups.size();++j){
                container.remove(MString("reaPencil_")+int(j));
            }
            boundGroups.resize(newCount);
            for(size_t j=0;j<newCount;++j){
                if(boundGroups[j]==resources->groups[j])continue;
                MString itemName=MString("reaPencil_")+int(j);
                if(boundGroups[j])container.remove(itemName);
                auto& g=*resources->groups[j];
                auto item=MRenderItem::Create(itemName,MRenderItem::DecorationItem,g.alpha>=0?MGeometry::kTriangles:MGeometry::kLines);
                item->setDrawMode(MGeometry::kAll);item->enable(true);item->setShader(g.shader);
                item->setSelectionMask(MSelectionMask());
                item->castsShadows(false);item->receivesShadows(false);
                item->setExcludedFromPostEffects(true);item->setWantConsolidation(false);
                container.add(item);
                MVertexBufferArray streams;for(auto& stream:g.streams)streams.addBuffer(stream.first,stream.second);
                if(!setGeometryForRenderItem(*item,streams,*g.indices,&g.box))throw std::runtime_error("Shader geometry binding failed");
                boundGroups[j]=resources->groups[j];
            }
        }
        auto iterator=container.getIterator();
        while(auto item=iterator->next())item->enable(true);
        iterator->destroy();
    }
    ~Draw()=default;
};
static const MString classification("drawdb/subscene/reaToonViewport"),registrant("ReaPencilRetainedGPU");
MStatus initializePlugin(MObject obj){
    MFnPlugin fn(obj,"ReaPencil independent project","0.8.10","Any");
    return MDrawRegistry::registerSubSceneOverrideCreator(classification,registrant,Draw::create);
}
MStatus uninitializePlugin(MObject){
    if(gDirectDrawVao && gRetGl.deleteVertexArrays){gRetGl.deleteVertexArrays(1,&gDirectDrawVao);gDirectDrawVao=0;}
    gDirectDrawMode=false;
    frameCache.reset();displayOwner=MObjectHandle();
    MStateManager::releaseBlendState(alphaDepthBlend);MStateManager::releaseDepthStencilState(alphaDepthWrite);alphaDepthBlend=nullptr;alphaDepthWrite=nullptr;
    MStateManager::releaseBlendState(lineBlend);MStateManager::releaseRasterizerState(lineRaster);MStateManager::releaseDepthStencilState(lineDepth);MStateManager::releaseDepthStencilState(lineDepthManual);
    lineBlend=nullptr;lineRaster=nullptr;lineDepth=nullptr;lineDepthManual=nullptr;
    legacyCurrent.reset();legacyPending.reset();groups.clear();submittedGroups.clear();
    shaderCache.clear();
    auto renderer=MRenderer::theRenderer();
    if(renderer){auto manager=renderer->getTextureManager();for(auto& pair:scopes)if(pair.second.texture)manager->releaseTexture(pair.second.texture);}
    for(auto& s:styles)if(renderer){if(s.texture)renderer->getTextureManager()->releaseTexture(s.texture);if(s.brushTexture)renderer->getTextureManager()->releaseTexture(s.brushTexture);}
    for(auto& m:brushMaps)if(renderer&&m.texture)renderer->getTextureManager()->releaseTexture(m.texture);brushMaps.clear();
    for(auto& a:alphaMasks)if(renderer&&a.texture)renderer->getTextureManager()->releaseTexture(a.texture);alphaMasks.clear();
    if(renderer && sheetTexture)renderer->getTextureManager()->releaseTexture(sheetTexture);
    sheetTexture=nullptr;
    styles.clear();scopes.clear();
    return MDrawRegistry::deregisterSubSceneOverrideCreator(classification,registrant);
}
