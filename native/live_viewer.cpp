#include <map>
#define NOMINMAX
#include <windows.h>
#include <shellapi.h>
#include <algorithm>
#include <chrono>
#include <thread>
#include <future>
#include <map>
#include <sstream>
#include <iomanip>
#include "live_packet.h"
#include "live_display.h"
#include "live_object_edits.h"
#include "live_settings.h"
#include "live_export.h"
#include "live_render.h"

using namespace live;
using Clock=std::chrono::steady_clock;
// Maya publishes tiny state snapshots by replacing the file. Standard
// ifstream denies FILE_SHARE_DELETE on Windows, blocking a simultaneous rename.
static std::istringstream readState(const Path& path){
    HANDLE h=CreateFileW(path.c_str(),GENERIC_READ,
        FILE_SHARE_READ|FILE_SHARE_WRITE|FILE_SHARE_DELETE,nullptr,OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,nullptr);
    if(h==INVALID_HANDLE_VALUE)return std::istringstream{};
    char bytes[1024];DWORD n=0;
    BOOL ok=ReadFile(h,bytes,sizeof(bytes),&n,nullptr);
    CloseHandle(h);
    return std::istringstream(ok&&n<sizeof(bytes)?std::string(bytes,n):std::string{});
}
// Maya may retire a generation between the state read and file lookup.
// A delete-pending file returns ERROR_ACCESS_DENIED, not file_not_found.
static bool layerReady(const Path& path){
    if(path.empty())return false;
    const DWORD flags=GetFileAttributesW(path.c_str());
    return flags!=INVALID_FILE_ATTRIBUTES&&!(flags&FILE_ATTRIBUTE_DIRECTORY);
}
// Large static vertex streams would otherwise occupy several GiB of
// committed memory in addition to Maya and DX12. Keep the cache read-only.
// If mapping is unavailable Stream::base uses the normal vector reader.
static uint64_t loadLiveBase(const Path& path,RtxSceneUpload& scene){
    Stream input(path,true);
    auto file=CreateFileW(path.c_str(),GENERIC_READ,FILE_SHARE_READ|FILE_SHARE_DELETE,
                          nullptr,OPEN_EXISTING,FILE_ATTRIBUTE_NORMAL,nullptr);
    if(file!=INVALID_HANDLE_VALUE){
        LARGE_INTEGER size{};
        if(GetFileSizeEx(file,&size) && size.QuadPart>=256ll*1024*1024){
            HANDLE section=CreateFileMappingW(file,nullptr,PAGE_READONLY,0,0,nullptr);
            if(section){
                auto view=static_cast<const uint8_t*>(MapViewOfFile(section,FILE_MAP_READ,0,0,0));
                CloseHandle(section);
                if(view){
                    input.mapping=std::shared_ptr<const uint8_t>(view,[](auto p){UnmapViewOfFile(p);});
                    input.mappedSize=size_t(size.QuadPart);
                }
            }
        }
        CloseHandle(file);
    }
    input.base(scene);
    return input.borrowedBytes;
}
static bool compareInk=false,compareExact=false;
static bool playing=true,dirty=true,quit=false;
static int current,first,last;
static double limit=0,sceneRate;
static RenderSettings renderSettings{};
static RenderRuntimeInfo renderInfo{};
static SettingsWindow settingsWindow;
static RenderWindow renderWindow;
static bool renderSettingsReset=false;
static bool renderJobPending=false;
#include "live_controls.h"
static LRESULT CALLBACK windowProc(HWND h,UINT msg,WPARAM key,LPARAM l){
    if(msg==WM_GETMINMAXINFO){auto m=(MINMAXINFO*)l;m->ptMinTrackSize={860,350};return 0;}
    if(msg==WM_SIZE){placeViewport(h);paintBar(h);return 0;}
    if(msg==WM_PAINT){PAINTSTRUCT ps;auto dc=BeginPaint(h,&ps);drawBar(h,dc);EndPaint(h,&ps);return 0;}
    if(msg==WM_CLOSE){
        if(renderWindow.progress.active){renderWindow.progress.cancelRequested=true;return 0;}
        quit=true;return 0;
    }
    if(msg==WM_KEYDOWN){
        if(key==VK_F9){renderWindow.toggle();paintBar(h);return 0;}
        if(renderWindow.progress.active){
            if(key==VK_ESCAPE){renderWindow.progress.cancelRequested=true;renderWindow.progress.statusLine=L"Cancelling...";renderWindow.refresh();}
            return 0;
        }
        if(key==VK_SPACE)playing=!playing;
        if(key==VK_HOME){playing=false;current=first;}
        if(key==VK_LEFT||key==VK_RIGHT||key=='D'||key=='F'){
            // Playback has already advanced current to the next render.
            int from=playing?shown:current;
            playing=false;
            current=std::clamp(from+((key==VK_RIGHT||key=='F')?1:-1),first,last);
        }
        if(key=='L'){lines=!lines;if(!lines&&!shading)shading=true;paintBar(h);}
        if(key=='S'){shading=!shading;if(!shading&&!lines)lines=true;paintBar(h);}
        if(key=='V'&&!(l&(1LL<<30))){exactLines=false;vectorLines=requiredLineMode==1||!vectorLines;lines=true;}
        if(key=='C'&&!cameraNames.empty())selectedCamera=(selectedCamera+1)%int(cameraNames.size());
        if(key==VK_F2){settingsWindow.toggle();paintBar(h);return 0;}
        if(key==VK_ESCAPE)quit=true;
        dirty=true;return 0;
    }
    if(msg==WM_LBUTTONUP||msg==WM_CAPTURECHANGED){
        videoSeek=seeking=false;if(GetCapture()==h)ReleaseCapture();return 0;
    }
    if(msg==WM_LBUTTONDOWN||msg==WM_MOUSEMOVE){
        RECT r;GetClientRect(h,&r);
        int x=short(LOWORD(l)),y=short(HIWORD(l))-r.bottom+barHeight;
        if(msg==WM_LBUTTONDOWN){
            if(y<0){
                if(!renderWindow.progress.active){
                    POINT pt{x,short(HIWORD(l))};
                    if(PtInRect(&imageArea,pt)){videoSeek=seeking=true;SetCapture(h);}
                }
            }else controlClick(h,x,y,r.right);
        }
        if(seeking){
            playing=false;dirty=true;
            int left=videoSeek?imageArea.left:16;
            int width=videoSeek?imageArea.right-imageArea.left:r.right-32;
            current=std::clamp(first+int(double(x-left)*(last-first)/std::max(1,width)+.5),first,last);
        }
        return 0;
    }
    return DefWindowProcW(h,msg,key,l);
}

struct Layout {
    size_t start[3]{},size[3]{};
    void append(RtxSceneUpload& base,RtxSceneUpload* variant){
        auto add=[&](int i,RtxGeometryGroup& dst,RtxGeometryGroup& src){
            size[i]=src.vertices.size();
            if(!variant)return;
            start[i]=dst.vertices.size();
            dst.vertices.resize(start[i]+size[i]);
            for(auto n:src.opaqueIndices)dst.opaqueIndices.push_back(uint32_t(start[i]+n));
            for(auto n:src.nonOpaqueIndices)dst.nonOpaqueIndices.push_back(uint32_t(start[i]+n));
            dst.opaqueTriMats.insert(dst.opaqueTriMats.end(),src.opaqueTriMats.begin(),src.opaqueTriMats.end());
            dst.nonOpaqueTriMats.insert(dst.nonOpaqueTriMats.end(),src.nonOpaqueTriMats.begin(),src.nonOpaqueTriMats.end());
        };
        auto& u=variant?*variant:base;
        add(0,base.dynGroupBoth,u.dynGroupBoth);
        add(1,base.dynGroupShadowOnly,u.dynGroupShadowOnly);
        add(2,base.dynGroupPrimaryOnly,u.dynGroupPrimaryOnly);
    }
};
static double queryDisplayHz(HWND hwnd){
    HMONITOR mon=MonitorFromWindow(hwnd,MONITOR_DEFAULTTONEAREST);
    MONITORINFOEXW mi{};mi.cbSize=sizeof(mi);
    if(GetMonitorInfoW(mon,&mi)){
        DEVMODEW dm{};dm.dmSize=sizeof(dm);
        if(EnumDisplaySettingsW(mi.szDevice,ENUM_CURRENT_SETTINGS,&dm)&&dm.dmDisplayFrequency>=24&&dm.dmDisplayFrequency<=1000)
            return double(dm.dmDisplayFrequency);
    }
    return 60.0;
}
static void mul4x4d(const double a[16],const double b[16],double out[16]){
    for(int r=0;r<4;++r){
        for(int c=0;c<4;++c){
            double s=0.0;
            for(int k=0;k<4;++k)s+=a[r*4+k]*b[k*4+c];
            out[r*4+c]=s;
        }
    }
}
static bool invert4x4d(const double m[16],double inv[16]){
    double a[4][8]={};
    for(int r=0;r<4;++r){
        for(int c=0;c<4;++c)a[r][c]=m[r*4+c];
        a[r][4+r]=1.0;
    }
    for(int col=0;col<4;++col){
        int piv=col;
        for(int r=col+1;r<4;++r)
            if(std::fabs(a[r][col])>std::fabs(a[piv][col]))piv=r;
        if(std::fabs(a[piv][col])<1e-12)return false;
        if(piv!=col)for(int c=0;c<8;++c)std::swap(a[col][c],a[piv][c]);
        const double d=a[col][col];
        for(int c=0;c<8;++c)a[col][c]/=d;
        for(int r=0;r<4;++r){
            if(r==col)continue;
            const double f=a[r][col];
            for(int c=0;c<8;++c)a[r][c]-=f*a[col][c];
        }
    }
    for(int r=0;r<4;++r)for(int c=0;c<4;++c)inv[r*4+c]=a[r][4+c];
    return true;
}
// Keep scale in cached poses for matrix interpolation. Shader camera axes
// and camera-cut dot products need unit vectors, as in the Maya viewport.
static void normalizeCameraBasis(RtxFrameParams& fp){
    auto normalize=[](float v[3],float x,float y,float z){
        const double len=std::sqrt(double(v[0])*v[0]+double(v[1])*v[1]+double(v[2])*v[2]);
        if(len>1.e-8 && std::isfinite(len)){
            for(int i=0;i<3;++i)v[i]=float(v[i]/len);
        }else{
            v[0]=x;v[1]=y;v[2]=z;
        }
    };
    normalize(fp.camRight,1,0,0);
    normalize(fp.camUp,0,1,0);
    normalize(fp.camFwd,0,0,-1);
}
static RtxFrameParams interpolateCameraParams(const RtxFrameParams& a,const RtxFrameParams& b,float alpha){
    if(alpha<=1e-4f)return a;
    if(alpha>=1.0f-1e-4f)return b;
    if(a.camIsOrtho!=b.camIsOrtho||!a.hasViewProjMatrices||!b.hasViewProjMatrices)
        return (alpha<0.5f)?a:b;
    auto len3=[](const float v[3]){return std::sqrt(double(v[0])*v[0]+double(v[1])*v[1]+double(v[2])*v[2]);};
    const double sr0=len3(a.camRight),sr1=len3(b.camRight);
    const double su0=len3(a.camUp),su1=len3(b.camUp);
    const double sf0=len3(a.camFwd),sf1=len3(b.camFwd);
    if(sf0<1e-8||sf1<1e-8||su0<1e-8||su1<1e-8||sr0<1e-8||sr1<1e-8)return (alpha<0.5f)?a:b;
    const double fwdDot=(double(a.camFwd[0])*b.camFwd[0]+double(a.camFwd[1])*b.camFwd[1]+double(a.camFwd[2])*b.camFwd[2])/(sf0*sf1);
    const double dx=double(b.camPos[0])-a.camPos[0],dy=double(b.camPos[1])-a.camPos[1],dz=double(b.camPos[2])-a.camPos[2];
    if(fwdDot<0.85||(dx*dx+dy*dy+dz*dz)>250000.0||std::fabs(double(b.camFovY)-a.camFovY)>0.35)
        return (alpha<0.5f)?a:b;

    const double w1=double(alpha),w0=1.0-w1;
    auto norm3=[](double v[3])->bool{
        double l=std::sqrt(v[0]*v[0]+v[1]*v[1]+v[2]*v[2]);
        if(l<1e-10)return false;
        v[0]/=l;v[1]/=l;v[2]/=l;return true;
    };
    auto cross3=[](const double u[3],const double v[3],double o[3]){
        o[0]=u[1]*v[2]-u[2]*v[1];o[1]=u[2]*v[0]-u[0]*v[2];o[2]=u[0]*v[1]-u[1]*v[0];
    };

    double fwd[3],up[3],right[3],eye[3],orig[3];
    for(int i=0;i<3;++i){
        fwd[i]=(a.camFwd[i]/sf0)*w0+(b.camFwd[i]/sf1)*w1;
        up[i]=(a.camUp[i]/su0)*w0+(b.camUp[i]/su1)*w1;
        eye[i]=a.camPos[i]*w0+b.camPos[i]*w1;
        orig[i]=(a.hasInvViewProjRel?a.camWorldOrigin[i]:a.camPos[i])*w0+(b.hasInvViewProjRel?b.camWorldOrigin[i]:b.camPos[i])*w1;
    }
    if(!norm3(fwd)||!norm3(up))return (alpha<0.5f)?a:b;
    cross3(fwd,up,right);
    if(!norm3(right))return (alpha<0.5f)?a:b;
    if(right[0]*a.camRight[0]+right[1]*a.camRight[1]+right[2]*a.camRight[2]<0.0){
        right[0]=-right[0];right[1]=-right[1];right[2]=-right[2];
    }
    cross3(right,fwd,up);
    if(!norm3(up))return (alpha<0.5f)?a:b;

    const double sr=sr0*w0+sr1*w1,su=su0*w0+su1*w1,sf=sf0*w0+sf1*w1;
    const double camWorld[16]={
        right[0]*sr, right[1]*sr, right[2]*sr, 0.0,
        up[0]*su,    up[1]*su,    up[2]*su,    0.0,
        -fwd[0]*sf,  -fwd[1]*sf,  -fwd[2]*sf,  0.0,
        orig[0],     orig[1],     orig[2],     1.0
    };
    double V[16];
    if(!invert4x4d(camWorld,V))return (alpha<0.5f)?a:b;
    double pD3d[16],pGl[16];
    for(int i=0;i<16;++i)pD3d[i]=double(a.projMatrix[i])*w0+double(b.projMatrix[i])*w1;
    for(int r=0;r<4;++r){
        pGl[r*4+0]=pD3d[r*4+0];
        pGl[r*4+1]=-pD3d[r*4+1];
        pGl[r*4+2]=pD3d[r*4+3]-2.0*pD3d[r*4+2];
        pGl[r*4+3]=pD3d[r*4+3];
    }
    double vp[16],invVp[16],camRotScale[16],invP[16],invVpRel[16];
    mul4x4d(V,pGl,vp);
    if(!invert4x4d(vp,invVp)||!invert4x4d(pGl,invP))
        return (alpha<0.5f)?a:b;
    std::memcpy(camRotScale,camWorld,sizeof(camRotScale));
    camRotScale[12]=camRotScale[13]=camRotScale[14]=0.0;camRotScale[15]=1.0;
    mul4x4d(invP,camRotScale,invVpRel);

    RtxFrameParams out=a;
    for(int i=0;i<16;++i){
        out.viewMatrix[i]=float(V[i]);
        out.projMatrix[i]=float(pD3d[i]);
        out.viewProj[i]=float(vp[i]);
        out.invViewProj[i]=float(invVp[i]);
        out.invViewProjRel[i]=float(invVpRel[i]);
    }
    for(int i=0;i<3;++i){
        out.camPos[i]=float(eye[i]);
        out.camWorldOrigin[i]=float(orig[i]);
        out.camRight[i]=float(right[i]*sr);
        out.camUp[i]=float(up[i]*su);
        out.camFwd[i]=float(fwd[i]*sf);
    }
    out.camFovY=float(a.camFovY*w0+b.camFovY*w1);
    out.camNear=float(a.camNear*w0+b.camNear*w1);
    out.camFar=float(a.camFar*w0+b.camFar*w1);
    out.dofFocusDist=float(a.dofFocusDist*w0+b.dofFocusDist*w1);
    out.dofApertureRadius=float(a.dofApertureRadius*w0+b.dofApertureRadius*w1);
    out.dofRotationRad=float(a.dofRotationRad*w0+b.dofRotationRad*w1);
    out.dofCurvature=float(a.dofCurvature*w0+b.dofCurvature*w1);
    out.dofAspectRatio=float(a.dofAspectRatio*w0+b.dofAspectRatio*w1);
    out.hasInvViewProjRel=true;
    out.hasViewProjMatrices=true;
    return out;
}
static void interpolateVertices(const std::vector<RtxVertex>& a,const std::vector<RtxVertex>& b,float alpha,std::vector<RtxVertex>& out){
    const size_t n=a.size();
    out.resize(n);
    const float w1=alpha,w0=1.0f-alpha;
    for(size_t i=0;i<n;++i){
        RtxVertex r=a[i];
        r.pos[0]=a[i].pos[0]*w0+b[i].pos[0]*w1;
        r.pos[1]=a[i].pos[1]*w0+b[i].pos[1]*w1;
        r.pos[2]=a[i].pos[2]*w0+b[i].pos[2]*w1;
        if(a[i].octNormal!=b[i].octNormal){
            float x0,y0,z0,x1,y1,z1;
            ObjectEdits::unpackOctNormalVp(a[i].octNormal,x0,y0,z0);
            ObjectEdits::unpackOctNormalVp(b[i].octNormal,x1,y1,z1);
            float nx=x0*w0+x1*w1,ny=y0*w0+y1*w1,nz=z0*w0+z1*w1;
            float len=std::sqrt(nx*nx+ny*ny+nz*nz);
            if(len>1e-6f)r.octNormal=packOctNormal(nx/len,ny/len,nz/len);
        }
        out[i]=r;
    }
}
static void interpolateInstances(const std::vector<RtxInstanceDesc>& a,const std::vector<RtxInstanceDesc>& b,float alpha,std::vector<RtxInstanceDesc>& out){
    if(a.size()!=b.size()){out=(alpha<0.5f)?a:b;return;}
    const size_t n=a.size();
    out.resize(n);
    const float w1=alpha,w0=1.0f-alpha;
    for(size_t i=0;i<n;++i){
        if(a[i].meshIdx!=b[i].meshIdx||a[i].instanceMask!=b[i].instanceMask){
            out[i]=(alpha<0.5f)?a[i]:b[i];
            continue;
        }
        RtxInstanceDesc d=a[i];
        for(int m=0;m<12;++m)d.transform[m]=a[i].transform[m]*w0+b[i].transform[m]*w1;
        // Preserve column scale during 3x3 rotational interpolation so rigid meshes never shrink mid-frame.
        for(int c=0;c<3;++c){
            float la=std::sqrt(a[i].transform[c]*a[i].transform[c]+a[i].transform[4+c]*a[i].transform[4+c]+a[i].transform[8+c]*a[i].transform[8+c]);
            float lb=std::sqrt(b[i].transform[c]*b[i].transform[c]+b[i].transform[4+c]*b[i].transform[4+c]+b[i].transform[8+c]*b[i].transform[8+c]);
            float ld=std::sqrt(d.transform[c]*d.transform[c]+d.transform[4+c]*d.transform[4+c]+d.transform[8+c]*d.transform[8+c]);
            float lt=la*w0+lb*w1;
            if(ld>1e-6f&&lt>1e-6f){
                float s=lt/ld;
                d.transform[c]*=s;d.transform[4+c]*=s;d.transform[8+c]*=s;
            }
        }
        out[i]=d;
    }
}
// A cached frame supplies its own Maya rigid transforms. Keep the material
// program and maps from the current look, updating just the object matrices.
struct RigidOsl {
    struct Actor {
        std::vector<std::pair<uint32_t,bool>> slots; // layer index, forward vs inverse
        float previous[12]={};
    };
    std::map<uint32_t,Actor> actors;
    std::map<uint32_t,uint32_t> meshByMaterial;
    bool indexed=false;

    // Keep in sync with osl_objects.matrix_slots. A raw samplerInfo.pointObj
    // carries an inverse matrix even when the material has no OSL program.
    static constexpr bool objectFlags(uint32_t flags){
        const auto op=flags>>24;
        return op==31 || op==34 || (op==30 && (flags&1u)) ||
               (op==9 && (flags&262146u)==262146u);
    }
    static bool objectLayer(const RtxWorldProjLayer& layer){
        static_assert(objectFlags((9u<<24)|(2u<<20)|262146u)); // pointObjY
        static_assert(!objectFlags((9u<<24)|(2u<<20)|262144u)); // pointWorldY
        static_assert(!objectFlags((9u<<24)|131072u)); // directional mask
        return objectFlags(layer.flags);
    }
    void bind(const Path& dir,const ObjectEdits& objects,const RtxSceneUpload& base,const Look& look){
        actors.clear();
        if(base.instanceMeshes.empty() || std::none_of(look.layers.begin(),look.layers.end(),objectLayer))return;
        // Index triangle assignments once per layout, never per slider edit.
        // Only Maya rigid meshes have a dedicated local-space prototype.
        if(!indexed){
            std::ifstream kinds(dir/"motionKinds");
            uint32_t id,kind;
            while(kinds>>id>>kind){
                if(kind!=1)continue;
                auto spans=objects.spans.find(id);
                if(spans==objects.spans.end())continue;
                for(const auto& r:spans->second){
                    if(r.instance>=base.instanceMeshes.size())continue;
                    uint32_t lastMat=~0u;
                    for(uint32_t i=0;i<r.size;++i){
                        auto mat=(*r.materials)[r.start+i]&0xffffu;
                        if(mat==lastMat)continue;
                        lastMat=mat;
                        auto& owner=meshByMaterial.emplace(mat,r.instance).first->second;
                        if(owner!=r.instance)owner=~0u; // Ambiguous older stream.
                    }
                }
            }
            indexed=true;
        }
        for(auto [mat,mesh]:meshByMaterial){
            if(mesh==~0u || mat>=base.materials.size())continue;
            const auto& m=base.materials[mat];
            size_t end=size_t(m.projLayerStart)+m.projLayerCount;
            if(end>look.layers.size())continue;
            for(uint32_t i=m.projLayerStart;i<end;++i){
                if(!objectLayer(look.layers[i]))continue;
                bool pair=(look.layers[i].flags>>24)==30;
                if(pair && i+1>=end)continue;
                auto& slots=actors[mesh].slots;
                slots.emplace_back(i,false);
                if(pair)slots.emplace_back(++i,true);
            }
        }
    }
    bool apply(const std::vector<RtxInstanceDesc>& instances,Look& look){
        bool changed=false;
        for(auto& [mesh,actor]:actors){
            // collectLiveInstances emits rigid prototypes first, in mesh order.
            if(mesh>=instances.size())continue;
            const auto& inst=instances[mesh];
            if(inst.meshIdx!=mesh || !inst.instanceMask || inst.overrideMatIdx>=0)continue;
            if(!std::memcmp(actor.previous,inst.transform,sizeof(actor.previous)))continue;
            // Transpose the DXR affine transform back to Maya row-vector layout.
            double world[16]={},inv[16];
            world[15]=1;
            for(int r=0;r<3;++r)for(int c=0;c<4;++c)world[c*4+r]=inst.transform[r*4+c];
            if(!invert4x4d(world,inv))continue;
            float rows[2][16];
            bool valid=true;
            for(int i=0;i<16;++i){
                rows[0][i]=float(inv[i]);rows[1][i]=float(world[i]);
                valid=valid && std::isfinite(rows[0][i]) && std::isfinite(rows[1][i]);
            }
            if(!valid)continue;
            std::memcpy(actor.previous,inst.transform,sizeof(actor.previous));
            for(auto [i,forward]:actor.slots){
                auto& dst=look.layers[i].worldToProjUv;
                if(!std::memcmp(dst,rows[forward],sizeof(dst)))continue;
                std::memcpy(dst,rows[forward],sizeof(dst));
                changed=true;
            }
        }
        return changed;
    }
};
static void run(HINSTANCE app,Path dir,UINT w,UINT h,bool test,bool acescg,bool testNative,std::ofstream& log){
    sessionDir=dir;shown=current;renderAspect=double(w)/h;
    renderSettings=test?RenderSettings{}:loadRenderSettings();
    // Maya owns the initial look. Keep playback, frame generation and export
    // controls local to the viewer. Each writer publishes by atomic rename.
    const auto incoming=dir/"previewQuality", claimed=dir/"previewQuality.read";
    const auto outgoing=dir/"liveQuality", staged=dir/"liveQuality.tmp";
    uint64_t qualityVersion=0;
    auto readPreviewQuality=[&](){
        if(!MoveFileExW(incoming.c_str(),claimed.c_str(),MOVEFILE_REPLACE_EXISTING))return false;
        RenderSettings next=renderSettings;
        std::ifstream in(claimed);
        uint64_t version=0;
        if(!(in>>next.upscaler>>next.dlssMode>>next.denoiseMode>>next.pausedTargetSamples>>version))return false;
        qualityVersion=version;
        next=sanitizeRenderSettings(next);
        if(next==renderSettings)return false;
        renderSettings=next;
        log<<"Preview quality "<<next.upscaler<<" "<<next.dlssMode<<" "<<next.denoiseMode<<" "<<next.pausedTargetSamples<<std::endl;
        return true;
    };
    readPreviewQuality();
    bool publishQuality=false;
    if(testNative){
        // Evaluate one OSL screen step at the output pixel pitch when
        // comparing derivatives. Regular Live and test keep their defaults.
        renderSettings.dlssMode=0;
        renderSettings.denoiseMode=0;
        log<<"Native comparison at "<<w<<"x"<<h<<std::endl;
    }
    renderInfo=RenderRuntimeInfo{};
    renderSettingsReset=false;
    std::ifstream(dir/"aspect")>>renderAspect;
    std::vector<std::string> cameraIds;
    auto loadCameras=[&](const Path& root){
        std::string selected=selectedCamera<int(cameraIds.size())?cameraIds[selectedCamera]:"";
        std::ifstream labels(root/"cameras"),ids(root/"cameraIds");
        cameraNames.clear();cameraIds.clear();selectedCamera=0;
        std::string line,id;
        while(std::getline(labels,line)){
            if(!std::getline(ids,id))id=line;
            if(id==selected)selectedCamera=int(cameraNames.size());
            cameraIds.push_back(id);
            int len=MultiByteToWideChar(CP_UTF8,0,line.data(),int(line.size()),nullptr,0);
            std::wstring name(len,0);
            MultiByteToWideChar(CP_UTF8,0,line.data(),int(line.size()),name.data(),len);
            cameraNames.push_back(name);
        }
        if(cameraNames.empty())throw std::runtime_error("No live camera");
        if(test)log<<"camera count "<<cameraNames.size()<<" selected "<<selectedCamera<<std::endl;
    };
    loadCameras(dir);
    HICON bigIcon=static_cast<HICON>(LoadImageW(app,MAKEINTRESOURCEW(1),IMAGE_ICON,GetSystemMetrics(SM_CXICON),GetSystemMetrics(SM_CYICON),LR_DEFAULTCOLOR));
    HICON smallIcon=static_cast<HICON>(LoadImageW(app,MAKEINTRESOURCEW(1),IMAGE_ICON,GetSystemMetrics(SM_CXSMICON),GetSystemMetrics(SM_CYSMICON),LR_DEFAULTCOLOR));
    WNDCLASSEXW wc{};
    wc.cbSize=sizeof(wc);
    wc.hbrBackground=(HBRUSH)GetStockObject(BLACK_BRUSH);
    wc.lpfnWndProc=windowProc;wc.hInstance=app;wc.lpszClassName=L"ReaPencilLive";wc.hCursor=LoadCursor(nullptr,IDC_ARROW);
    wc.hIcon=bigIcon;wc.hIconSm=smallIcon;
    RegisterClassExW(&wc);
    float scale=std::min({1.f,0.8f*GetSystemMetrics(SM_CXSCREEN)/w,0.8f*GetSystemMetrics(SM_CYSCREEN)/h});
    RECT size={0,0,std::max(790L,LONG(w*scale)),LONG(h*scale)+barHeight};
    AdjustWindowRect(&size,WS_OVERLAPPEDWINDOW,FALSE);
    HWND hwnd=CreateWindowW(wc.lpszClassName,L"ReaPencil Live  |  Loading DX12",WS_OVERLAPPEDWINDOW|WS_CLIPCHILDREN,
        CW_USEDEFAULT,CW_USEDEFAULT,size.right-size.left,size.bottom-size.top,nullptr,nullptr,app,nullptr);
    if(!hwnd)throw std::runtime_error("Window creation failed");
    if(bigIcon)SendMessageW(hwnd,WM_SETICON,ICON_BIG,reinterpret_cast<LPARAM>(bigIcon));
    if(smallIcon)SendMessageW(hwnd,WM_SETICON,ICON_SMALL,reinterpret_cast<LPARAM>(smallIcon));
    viewport=CreateWindowW(L"STATIC",nullptr,WS_CHILD|WS_VISIBLE|WS_DISABLED,0,0,w,h,hwnd,nullptr,app,nullptr);
    placeViewport(hwnd);
    if(!test){ShowWindow(hwnd,SW_SHOW);UpdateWindow(hwnd);}
    wchar_t exe[32768];GetModuleFileNameW(nullptr,exe,32768);
    const std::string shaderDir=(Path(exe).parent_path().parent_path().parent_path()/"scripts/reatoon/shaders").u8string();
    log<<"starting DX12"<<std::endl;
    RtxEngine engine;
    auto require=[&](bool ok){if(!ok)throw std::runtime_error("Renderer: "+engine.lastError());};
    ShaderProgress shaderProgress(ShaderProgress::Task::Live);
    auto prepare=[&](auto task){
        auto loading=Clock::now();
        auto pending=std::async(std::launch::async,task);
        while(pending.wait_for(std::chrono::milliseconds(80))!=std::future_status::ready){
            MSG event;
            while(PeekMessageW(&event,nullptr,0,0,PM_REMOVE)){TranslateMessage(&event);DispatchMessageW(&event);}
            if(quit||std::filesystem::exists(dir/"stop"))ExitProcess(0);
            auto seconds=std::chrono::duration_cast<std::chrono::seconds>(Clock::now()-loading).count();
            auto title=L"ReaPencil Live   |   Preparing DX12 shaders   "+std::to_wstring(seconds)+L" s   |   Esc  Cancel";
            SetWindowTextW(hwnd,title.c_str());
        }
        require(pending.get());
    };
    auto loading=Clock::now();
    // Load the first look once. The driver can build the correct shader
    // while the host initializes display resources and loads geometry.
    Look look;
    RtxSceneUpload base;
    bool initialLook=true;
    look.sync(dir,0,base);
    engine.requestScenePipeline(base.materials,look.layers,reatoon_rtx::PathLighting::from(look.params.volFogMode!=0,look.params.skyIntensity,look.lights));
    prepare([&]{return engine.initialize(shaderDir,&shaderProgress);});
    log<<"engine initialized ms "<<std::chrono::duration_cast<std::chrono::milliseconds>(Clock::now()-loading).count()<<std::endl;
    renderInfo.displayW=w;
    renderInfo.displayH=h;
    renderInfo.targetSamples=renderSettings.pausedTargetSamples;
    renderInfo.dlssAvailable=engine.isDlssAvailable();
    renderInfo.dlssRrAvailable=engine.isDlssRrAvailable();
    renderInfo.dlssFgAvailable=engine.isDlssFgAvailable();
    renderInfo.dlssFgMaxMult=engine.dlssFgMaxMultiplier();
    renderInfo.fsrFgAvailable=(renderSettings.upscaler==1u)?engine.isFsrFgAvailable():false;
    renderInfo.displayHz=queryDisplayHz(hwnd);
    renderInfo.oidnDeviceType=engine.oidnDeviceType();
    renderInfo.oidnDetected=(renderInfo.oidnDeviceType!=0)||RtxEngine::probeOidnInstalled(shaderDir);
    renderInfo.dlssInfo=utf8ToWideSettings(engine.dlssStatusString());
    renderInfo.dlssFgInfo=utf8ToWideSettings(engine.dlssFgStatusString());
    renderInfo.oidnInfo=utf8ToWideSettings(engine.oidnStatusString());
    bool fsrFgProbed=(renderSettings.upscaler==1u);
    if(!test){
        settingsWindow.create(app,hwnd,&renderSettings,&renderInfo,true,[&](bool needsReset){
            // Increasing the target does not need a render reset, but is still an edit.
            publishQuality=true;
            if(needsReset){renderSettingsReset=true;dirty=true;}
            paintBar(hwnd);
        });
        auto md=loadMayaRenderDefaults(dir,w,h,first,last);
        renderWindow.initDefaults(md,w,h,first,last,sceneRate,&renderInfo);
        renderWindow.create(app,hwnd,
            [&]{renderJobPending=true;},
            [&]{renderWindow.progress.cancelRequested=true;});
    }
    std::filesystem::file_time_type renderDefaultsStamp{};
    std::filesystem::file_time_type viewLutStamp{};
    {
        std::error_code ec;
        renderDefaultsStamp=std::filesystem::last_write_time(dir/"renderDefaults",ec);
        viewLutStamp=std::filesystem::last_write_time(dir/"viewLut",ec);
    }
    auto nextDefaultsCheck=Clock::now()+std::chrono::seconds(1);
    Display display(viewport,engine,w,h,shaderProgress);
    shaderProgress.close();
    SetWindowTextW(hwnd,L"ReaPencil Live  |  Loading scene");
    display.acescg=acescg;
    ViewLut viewLut;
    if(loadViewLutFile(dir/"viewLut",viewLut)){
        display.setViewLut(viewLut);
    }
    Path sceneDir=dir;
    int sceneVersion=0;
    std::map<int,Layout> layouts;
    size_t counts[3]{};
    std::vector<RtxVertex> combined,verts;
    std::vector<RtxInstanceDesc> inst;
    ObjectEdits objects;
    RigidOsl rigidOsl;
    bool staticEdgesRead=false,staticEdgesDirty=true;
    auto loadGeometry=[&](){
        layouts.clear();
        objects=ObjectEdits{};
        rigidOsl=RigidOsl{};
        staticEdgesRead=false;
        staticEdgesDirty=true;
        if(display.gpuInk.hardEdges[0]){
            engine.waitInteropDx12Done();
            display.gpuInk.hardEdges[0].Reset();
            display.gpuInk.edgeCounts[0]=0;
        }
        if(!initialLook)base=RtxSceneUpload{};
        const auto borrowed=loadLiveBase(sceneDir/"base",base);
        if(test)log<<"mapped static vertex bytes "<<borrowed<<std::endl;
        layouts[first].append(base,nullptr);
        for(int i=first+1;i<=last;++i){
            auto p=sceneDir/("variant"+std::to_string(i));
            if(!std::filesystem::exists(p))continue;
            RtxSceneUpload other;
            Stream variant(p,true);
            variant.group(other.dynGroupBoth);
            variant.group(other.dynGroupShadowOnly);
            variant.group(other.dynGroupPrimaryOnly);
            layouts[i].append(base,&other);
        }
        objects.index(base);
        counts[0]=base.dynGroupBoth.vertices.size();
        counts[1]=base.dynGroupShadowOnly.vertices.size();
        counts[2]=base.dynGroupPrimaryOnly.vertices.size();
        for(int i=0;i<3;++i)objects.original[i]=counts[i];
        combined.resize(counts[0]+counts[1]+counts[2]);
    };
    loadGeometry();
    int revision=0;
    int presentedRevision=-1;
    auto routed=[&](uint32_t packed){
        auto id=packed>>16;
        if(id>=look.routing.size() || look.routing[id]<0)return packed;
        return (packed&0xffff0000u)|uint32_t(look.routing[id]);
    };
    auto routeEdges=[&](std::vector<HardEdge>& hard){
        if(!look.routing.empty())for(auto& e:hard){e.info=routed(e.info);e.second=routed(e.second);}
    };
    // Shading-only sessions need neither the static edge file nor its D3D
    // upload heap. Keep the unedited data for future reassignments and Undo.
    auto uploadStaticEdges=[&](LiveInk& ink){
        if(!staticEdgesRead){
            if(std::filesystem::exists(sceneDir/"hardStatic")){
                Stream fixed(sceneDir/"hardStatic",true);
                fixed.vec(objects.fixed);
            }
            staticEdgesRead=true;
            if(test)log<<"static edge cache "<<objects.fixed.size()<<std::endl;
        }
        if(objects.edits.empty()&&look.routing.empty()){
            ink.uploadHard(display.dev.Get(),objects.fixed,0);
        }else{
            auto hard=objects.fixed;
            objects.lines(hard,inst,0,false);
            routeEdges(hard);
            ink.uploadHard(display.dev.Get(),hard,0);
        }
    };
    bool edited=false;
    auto update=[&](){
        auto oldRoutes=look.routing;
        if(!initialLook) {
            look.sync(sceneDir,revision,base);
            engine.requestScenePipeline(base.materials,look.layers,reatoon_rtx::PathLighting::from(look.params.volFogMode!=0,look.params.skyIntensity,look.lights));
        }
        initialLook=false;
        display.setImager(look.imager);
        engine.uploadUdimTables(look.sets.data(),UINT(look.sets.size()),look.tiles.data(),UINT(look.tiles.size()));
        require(engine.uploadToonData(look.toon.data(),look.toon.size()));
        engine.uploadLightLinkMasks(look.masks.data(),look.params.lightLinkObjCount);
        engine.uploadLightBlockers(look.blockers.data(),UINT(look.blockers.size()));
        engine.uploadMeshLightTris(look.mesh.data(),UINT(look.mesh.size()));
        if(look.width&&look.height)require(engine.uploadSkyEnv(look.width,look.height,look.pixels.data()));
        if(!revision)require(engine.uploadScene(base));
        else {
            require(engine.updateMaterials(base.materials,base.textures));
            auto path=sceneDir/("edit"+std::to_string(revision));
            bool packet=std::filesystem::exists(path);
            if(look.routing!=oldRoutes||packet){
                edited=true;
                std::vector<RtxTriMatPatch> changes;
                bool rebuild=packet&&objects.apply(path,base,last-first+1,revision,changes);
                if(packet)std::filesystem::remove(path);
                for(size_t id=1;id<look.routing.size();++id){
                    if(look.routing[id]<0||(id<oldRoutes.size()&&look.routing[id]==oldRoutes[id]))continue;
                    auto it=objects.spans.find(uint32_t(id));
                    if(it==objects.spans.end())continue;
                    uint32_t value=uint32_t(id<<16)|uint32_t(look.routing[id]);
                    for(auto& r:it->second){
                        auto firstMat=r.materials->begin()+r.start;
                        std::fill_n(firstMat,r.size,value);
                        changes.push_back({r.first,std::vector<uint32_t>(r.size,value)});
                    }
                }
                if(rebuild){
                    RtxGeometryGroup empty;
                    bool incremental=engine.updateDynamicAndOverlay(base.dynGroupBoth,base.dynGroupShadowOnly,
                            base.dynGroupPrimaryOnly,empty,empty,empty,objects.retired,base.materials,base.textures,changes,inst);
                    if(!incremental)require(engine.uploadScene(base));
                    if(test)log<<"geometry incremental "<<incremental<<" retired "<<objects.retired.size()<<std::endl;
                }
                else if(!changes.empty()){
                    RtxGeometryGroup empty;
                    require(engine.updateOverlay(empty,empty,empty,base.materials,base.textures,changes,inst));
                }
                staticEdgesDirty=true;
                if(test)log<<"material patches "<<changes.size()<<" topology "<<rebuild<<" objects "<<objects.edits.size()<<std::endl;
            }
        }
        if(last>first){
            if(edited)rigidOsl=RigidOsl{};
            rigidOsl.bind(sceneDir,objects,base,look);
            if(revision)rigidOsl.apply(inst,look);
        }
        require(engine.uploadProjLayers(look.layers.data(),look.layers.size()));
        if(engine.needsScenePipeline()){
            prepare([&]{return engine.prepareScenePipeline();});
            log<<"path pipeline "<<engine.pipelineInfo()<<std::endl;
        }
        log<<"look "<<revision<<" mats "<<base.materials.size()<<" tex "<<base.textures.size()<<" lights "<<look.lights.size()<<" toon "<<look.params.toonLightCount<<" sky "<<look.width<<"x"<<look.height<<" intensity "<<look.params.skyIntensity<<std::endl;
        dirty=true;
    };
    update();
    auto updateInstances=[&](const std::vector<RtxInstanceDesc>& instances){
        require(engine.updateInstances(instances));
        if(rigidOsl.apply(instances,look))
            require(engine.uploadProjLayers(look.layers.data(),look.layers.size()));
    };
    // Object edits reference the original CPU triangle spans throughout playback.

    auto begin=Clock::now(),loop=begin;
    int report=0;
    int rendered=0,previous=first-1,pausedSamples=0;
    double fps=0;
    RtxFrameParams cam{};
    std::vector<RtxFrameParams> cameras;
    std::map<int,std::vector<RtxFrameParams>> liveCameras, liveLenses;
    bool lensEnabled=true;
    int cameraRevision=0,shapeRevision=0;
    // Keys are offsets in the original scene. Deltas stay relative to that
    // scene so repeated topology edits and Undo do not accumulate drift.
    struct Span { uint32_t size; int64_t delta; };
    std::map<uint32_t,Span> ranges[3][3];
    auto resolve=[&](unsigned slot,unsigned kind,uint32_t key,uint32_t& count,uint32_t size){
        auto& spans=ranges[slot][kind];
        int64_t pos=key;
        for(auto& pair:spans){
            if(pair.first>=key)break;
            pos+=pair.second.delta;
        }
        auto original=count;
        if(spans.count(key))count=spans.at(key).size;
        if(size==original)spans.erase(key);
        else spans[key]={size,int64_t(size)-original};
        return size_t(pos);
    };
    int generation=0,pose=-1,oldCamera=-1;
    int inkVector=0,requestedVector=0,inkVersion=-1,inkCamera=-1,requestedCamera=-1,requestedFrame=first-1;
    int fxVersion=0,styleVersion=0,autoLineMode=-1;
    if(!display.gpuInk.load(dir/"styles1"))throw std::runtime_error("Missing line styles");
    std::vector<float> fx(size_t(last-first+1)*46,0);
    // Python shares a line packet only for verified static camera/geometry streams.
    if(!std::filesystem::exists(dir/"lineLayout"))
        std::ofstream(dir/"lineLayout")<<sizeof(RtxFrameParams);
    int initialFrame=first;
    const bool captureConverged = test && std::filesystem::exists(dir/"captureConverged");
    bool still=bool(std::ifstream(dir/"still")>>initialFrame);
    if(still){
        current=std::clamp(initialFrame,first,last);
        playing=false;
        log<<"still frame "<<current<<std::endl;
    }
    bool sharedInk=false;
    bool wasRunning=false;
    auto repaint=Clock::now(),checkSync=repaint;
    bool poseMode=false;
    auto poseUntil=repaint;
    bool fgWasActive=false;
    int fgPrevFrame=first-1,fgPrevCamera=-1;
    int prevRenderFrame=first-1,prevRenderCamera=-1;
    double fgPrevScenePos=-1.0,prevRenderScenePos=-1.0;
    double playScenePos=0.0;
    bool playSubActive=false;
    uint32_t fgPrevMult=1,fgPrevUpscaler=renderSettings.upscaler;
    uint32_t fgAutoCur=1,fgAutoCand=1,fgAutoFrames=0,fgRealFrames=0;
    double emaWorkMs=(sceneRate>0.0)?(1000.0/sceneRate):16.67;
    double emaCycleMs=(sceneRate>0.0)?(1000.0/sceneRate):16.67;
    bool emaWorkInit=false,emaCycleInit=false;
    bool lastSubmitValid=false;
    auto lastSubmitTime=repaint;
    auto playStepTime=repaint;
    double fgFracStep=0.0;
    bool playClockValid=false;
    auto playOriginTime=repaint;
    int playOriginFrame=first;
    int64_t playStepTotal=0;
    double playClockRate=limit;
    std::vector<float> fsrFgDepth;
    struct FrameSnap {
        int frameNum=-1;
        uint64_t stamp=0;
        std::vector<RtxFrameParams> cameras;
        std::vector<RtxVertex> stream;
        std::vector<RtxInstanceDesc> inst;
        std::vector<HardEdge> hard;
        bool valid=false;
    };
    FrameSnap frameCache[2];
    uint64_t frameCacheTick=0;
    int hardUploadedFrame=-1;
    std::vector<RtxVertex> interpVerts;
    std::vector<RtxInstanceDesc> interpInst;
    auto invalidateFrameCache=[&](){
        frameCache[0].valid=frameCache[1].valid=false;
        hardUploadedFrame=-1;
    };
    auto waitUntilInterruptible=[&](auto targetTime)->bool{
        const auto target=std::chrono::time_point_cast<Clock::duration>(targetTime);
        for(;;){
            auto now=Clock::now();
            if(now>=target)return true;
            MSG m;
            while(PeekMessageW(&m,nullptr,0,0,PM_REMOVE)){TranslateMessage(&m);DispatchMessageW(&m);}
            if(quit||!playing||dirty)return false;
            auto remUs=std::chrono::duration_cast<std::chrono::microseconds>(target-now).count();
            if(remUs>2000)Sleep(1);
            else std::this_thread::yield();
        }
    };
    statusText=L"LIVE";
    while(!quit){
        MSG msg;
        while(PeekMessageW(&msg,nullptr,0,0,PM_REMOVE)){TranslateMessage(&msg);DispatchMessageW(&msg);}
        if(quit||std::filesystem::exists(dir/"stop"))break;
        if(IsIconic(hwnd)){Sleep(10);continue;}
        auto start=Clock::now();
        if(start>=checkSync){
            checkSync=start+std::chrono::milliseconds(lines?12:30);
            if(!test&&publishQuality){
                std::ofstream out(staged);
                out<<renderSettings.upscaler<<" "<<renderSettings.dlssMode<<" "
                   <<renderSettings.denoiseMode<<" "<<renderSettings.pausedTargetSamples<<" "<<qualityVersion;
                out.close();
                if(out&&MoveFileExW(staged.c_str(),outgoing.c_str(),MOVEFILE_REPLACE_EXISTING))publishQuality=false;
            }
            if(!test&&!publishQuality&&readPreviewQuality()){
                renderSettingsReset=true;
                dirty=true;
                settingsWindow.refresh();
            }
            int nextScene=0,committed=0;
            if(readState(dir/"sceneVersion")>>nextScene>>committed && nextScene>sceneVersion){
                sceneVersion=nextScene;
                sceneDir=dir/("scene"+std::to_string(sceneVersion));
                if(std::filesystem::exists(sceneDir/"cameras"))loadCameras(sceneDir);
                liveCameras.clear();liveLenses.clear();
                requestedCamera=-2;
                oldCamera=-1;
                inkVersion=-1;
                lineCount=0;
                loadGeometry();
                look=Look{};
                revision=0;
                presentedRevision=-1;
                update();

                for(auto& group:ranges)for(auto& span:group)span.clear();
                shapeRevision=0;
                generation=committed;
                still=std::filesystem::exists(sceneDir/"still");
                previous=first-1;
                invalidateFrameCache();
                engine.resetAccumulation();
                dirty=true;
                log<<"scene revision "<<sceneVersion<<std::endl;
                std::ofstream(dir/("sceneReady"+std::to_string(sceneVersion)))<<1;
            }
            int nextStyle=0;
            if(readState(dir/"styleVersion")>>nextStyle&&nextStyle!=styleVersion&&
               display.gpuInk.load(dir/("styles"+std::to_string(nextStyle)))){
                styleVersion=nextStyle;dirty=true;
                int mode=0;
                if(!compareInk&&!compareExact&&readState(dir/"lineMode")>>mode&&mode!=autoLineMode){
                    // Keep explicit choices across edits within the same feature set.
                    vectorLines=mode==1;
                    exactLines=mode==2;
                    requiredLineMode=autoLineMode=mode;
                    log<<"automatic line mode "<<mode<<std::endl;
                }
            }
            int nextFx=0;
            auto fxState=readState(dir/"fxVersion");
            if(fxState>>nextFx && nextFx!=fxVersion){
                int before=1,enabled=1;
                fxState>>before>>enabled;
                std::ifstream file(dir/("fx"+std::to_string(nextFx)),std::ios::binary);
                if(file.read((char*)fx.data(),fx.size()*sizeof(float))){
                    display.beforeFx=before!=0;lensEnabled=enabled!=0;
                    fxVersion=nextFx;dirty=true;
                    log<<"post "<<fxVersion<<std::endl;
                }
            }
            int version,channel,count;
            auto inkState=readState(dir/"inkState");
            int nextVector=0,shared=0,inkScene=sceneVersion;
            if(inkState>>version>>channel>>count>>nextVector){
                inkState>>shared;
                if(!(inkState>>inkScene))inkScene=sceneVersion; // Older caches.
            }else inkScene=-1;
            if(inkScene==sceneVersion){
                inkVector=nextVector;
                sharedInk=shared!=0;
                if(inkVersion!=version||inkCamera!=channel||lineCount!=count){
                    if(test)log<<"line cache "<<version<<" camera "<<channel<<" frames "<<count<<std::endl;
                    if(inkVersion!=version||inkCamera!=channel)display.gpuInk.clearVectors();
                    inkVersion=version;inkCamera=channel;lineCount=count;
                    if(lines&&(!playing||poseMode))dirty=true;
                }
            }
            auto sync=readState(dir/"status");
            std::string label;
            if(sync>>progress>>label){
                statusText=std::wstring(label.begin(),label.end());

            }
            bool changedShape=false;
            while(std::filesystem::exists(sceneDir/("shape"+std::to_string(shapeRevision+1)))){
                auto path=sceneDir/("shape"+std::to_string(++shapeRevision));
                {
                    Stream input(path,true);
                    std::vector<RtxVertex> data;
                    for(;;){
                        uint32_t slot=0,index=0,count=0,kind=0;input.pod(slot);
                        if(slot==~0u)break;
                        input.pod(index);input.pod(count);input.pod(kind);input.vec(data);
                        if(slot>2||kind>2)throw std::runtime_error("Invalid mesh range");
                        auto& group=slot==0?base.groupBoth:slot==1?base.groupShadowOnly:base.groupPrimaryOnly;
                        auto v=resolve(slot,0,index,count,uint32_t(data.size()));
                        auto splice=[](auto& dst,size_t at,size_t old,const auto& src){
                            if(at>dst.size()||old>dst.size()-at)throw std::runtime_error("Invalid mesh span");
                            auto it=dst.begin()+at;
                            if(old==src.size())std::copy(src.begin(),src.end(),it);
                            else dst.insert(dst.erase(it,it+old),src.begin(),src.end());
                        };
                        group.makeVerticesWritable();
                        splice(group.vertices,v,count,data);
                        if(kind){
                            uint32_t tri,n;input.pod(tri);input.pod(n);
                            std::vector<uint32_t> ids,mats;
                            input.vec(ids);input.vec(mats);
                            if(ids.size()!=3*mats.size()||mats.empty())throw std::runtime_error("Invalid triangle span");
                            auto t=resolve(slot,kind,tri,n,uint32_t(mats.size()));
                            if(count!=data.size()){
                                for(auto list:{&group.opaqueIndices,&group.nonOpaqueIndices})
                                    for(auto& id:*list)if(id>=v+count)id=uint32_t(id-count+data.size());
                            }
                            for(auto& id:ids)id+=uint32_t(v);
                            splice(kind==1?group.opaqueIndices:group.nonOpaqueIndices,t*3,n*3,ids);
                            // A static shape packet carries the launch-time shader IDs.
                            // A transform owns positions only. Keep live per-face edits
                            // for matching spans and route resized spans to the live SG.
                            auto& currentMats=kind==1?group.opaqueTriMats:group.nonOpaqueTriMats;
                            if(t>currentMats.size()||n>currentMats.size()-t)
                                throw std::runtime_error("Invalid material span");
                            for(size_t k=0;k<mats.size();++k){
                                if(n==mats.size() && (currentMats[t+k]>>16)==(mats[k]>>16))
                                    mats[k]=currentMats[t+k];
                                mats[k]=routed(mats[k]);
                            }
                            if(test)log<<"shape material "<<(mats.front()>>16)<<" slot "<<(mats.front()&65535u)<<std::endl;
                            splice(currentMats,t,n,mats);
                        }
                        changedShape=true;
                    }
                }
                std::filesystem::remove(path);
            }
            if(changedShape){
                objects.index(base);require(engine.uploadScene(base));engine.resetAccumulation();
                previous=first-1;invalidateFrameCache();dirty=true;
                if(test)log<<"mesh revision "<<shapeRevision<<std::endl;
            }
            int latestCamera=cameraRevision;
            while(std::filesystem::exists(dir/("camera"+std::to_string(latestCamera+1)))) ++latestCamera;
            while(cameraRevision<latestCamera){
                auto path=dir/("camera"+std::to_string(++cameraRevision));
                int index=-1,lensOnly=0;
                {std::ifstream indexFile(path/"index"); indexFile>>index>>lensOnly;}
                if(index>=0){
                    Stream stream(path/"camera.tmp",true);
                    std::vector<RtxFrameParams> values;
                    stream.vec(values);
                    if(values.size()==1||values.size()==size_t(last-first+1)){
                        // A full sample includes the lens evaluated with the new
                        // projection, camera scale and focus target transform.
                        // Retaining an older lens override would mask that DOF.
                        if(!lensOnly)liveLenses.erase(index);
                        (lensOnly?liveLenses:liveCameras)[index]=std::move(values);
                        if(test)log<<"camera update "<<index<<" lens "<<lensOnly<<std::endl;
                    }
                }else {liveCameras.clear();liveLenses.clear();}
                std::filesystem::remove(path/"index");
                std::filesystem::remove(path/"camera.tmp");
                std::filesystem::remove(path);
                dirty=true;
                if(cameraRevision==1)log<<"camera stream active"<<std::endl;
            }
            auto seek=readState(dir/"followFrame");
            int seekRevision=0,seekFrame=0;
            static int lastSeek=0;
            if(seek>>seekRevision>>seekFrame && seekRevision!=lastSeek){
                lastSeek=seekRevision;
                if(follow){
                    current=pose=std::clamp(seekFrame,first,last);
                    poseMode=true;dirty=true;poseUntil=start;
                }
            }
            auto batch=dir/("batch"+std::to_string(generation+1));
            if(std::filesystem::exists(batch)){
                std::ifstream manifest(batch/"frames");
                int frame;bool preview=false;
                manifest>>preview;
                while(manifest>>frame){
                    auto file=framePath(batch,frame);
                    auto dst=framePath(sceneDir,frame);
                    if(frame<first||frame>last||!MoveFileExW(file.c_str(),dst.c_str(),MOVEFILE_REPLACE_EXISTING))
                        throw std::runtime_error("Frame commit failed");
                    if(preview){
                        // Wake a converged, paused viewer even when the edit is on another frame.
                        pose=frame;poseMode=true;current=frame;dirty=true;
                        poseUntil=start+std::chrono::milliseconds(450);
                    }
                    if(frame==previous){previous=first-1;dirty=true;}
                }
                invalidateFrameCache();
                manifest.close();
                std::filesystem::remove(batch/"frames");std::filesystem::remove(batch);
                ++generation;
                if(test)log<<"sync "<<generation<<" frame "<<current<<std::endl;
            }
        }
        if(poseMode&&start>=poseUntil&&!follow)poseMode=false;
        if(poseMode&&current!=pose)poseMode=false;
        bool running=playing&&!poseMode&&!follow;
        int wanted=lines&&(exactLines||vectorLines)?selectedCamera:-1;
        // A seek or an edit may invalidate the middle of a running range.
        // Prioritize the missing frame over the worker's sequential prefetch.
        if(int(vectorLines)!=requestedVector||wanted!=requestedCamera||
           (lines&&(running!=wasRunning||((!running||(exactLines&&lineWaiting))&&requestedFrame!=current)))){
            requestedVector=vectorLines;requestedCamera=wanted;requestedFrame=current;wasRunning=running;
            std::ofstream message(dir/"pencil.tmp");
            message<<wanted<<" "<<current<<" "<<running<<" "<<vectorLines<<" "<<sceneVersion;
            message.close();
            if(!MoveFileExW((dir/"pencil.tmp").c_str(),(dir/"pencil").c_str(),MOVEFILE_REPLACE_EXISTING))
                requestedCamera=-2;
        }
        if(oldCamera!=selectedCamera){
            oldCamera=selectedCamera;dirty=true;engine.resetAccumulation();
            log<<"camera "<<selectedCamera<<std::endl;
        }
        if(display.lines!=lines){
            display.lines=lines;dirty=true;
            log<<"lines "<<lines<<std::endl;
        }
        if(display.shading!=shading){
            display.shading=shading;dirty=true;
            log<<"shading "<<shading<<std::endl;
        }
        Path layer;
        if(wanted>=0&&inkCamera==selectedCamera&&inkVector==int(vectorLines)&&inkVersion>=0)
            layer=dir/("ink"+std::to_string(inkVersion))/std::to_string(sharedInk?first:current);
        // Draw current-view GPU edges until precise mapped strokes arrive.
        bool waitInk=wanted>=0&&!compareInk&&!layerReady(layer);
        if(waitInk!=lineWaiting){
            lineWaiting=waitInk;
            if(!running)dirty=true;
            log<<"line wait "<<lineWaiting<<" frame "<<current<<" shared "<<sharedInk<<std::endl;
        }
        if(renderSettingsReset){
            renderSettingsReset=false;
            display.flushBurst();
            engine.resetAccumulation();
            engine.resetFrameGen();
            fgWasActive=false;
            fgRealFrames=0;
            emaWorkInit=false;
            emaCycleInit=false;
            lastSubmitValid=false;
            playClockValid=false;
            pausedSamples=0;
            dirty=true;
        }
        if(renderSettings.upscaler==1u&&!fsrFgProbed){
            fsrFgProbed=true;
            renderInfo.fsrFgAvailable=engine.isFsrFgAvailable();
        }
        if(start>=repaint){
            displayFps=running?fps:0;
            renderInfo.paused=!running;
            renderInfo.targetSamples=renderSettings.pausedTargetSamples;
            renderInfo.displayHz=queryDisplayHz(hwnd);
            if(!running)renderInfo.activeFgMult=1u;
            if(settingsWindow.isVisible()){
                renderInfo.oidnDeviceType=engine.oidnDeviceType();
                renderInfo.dlssInfo=utf8ToWideSettings(engine.dlssStatusString());
                renderInfo.dlssFgInfo=utf8ToWideSettings(engine.dlssFgStatusString());
                renderInfo.oidnInfo=utf8ToWideSettings(engine.oidnStatusString());
                renderInfo.altUpscalerInfo=utf8ToWideSettings(engine.altUpscalerInfo());
                settingsWindow.refresh();
            }
            paintBar(hwnd);repaint=start+std::chrono::milliseconds(50);
        }
        int latest=revision;
        while(std::filesystem::exists(sceneDir/("look"+std::to_string(latest+1)))){
            ++latest;
            if(std::filesystem::exists(sceneDir/("edit"+std::to_string(latest))))break;
        }
        if(latest!=revision){
            revision=latest;edited=false;update();
            if(edited){previous=first-1;invalidateFrameCache();}
            for(auto i=latest-1;i>=0&&std::filesystem::exists(sceneDir/("look"+std::to_string(i)));--i)
                std::filesystem::remove(sceneDir/("look"+std::to_string(i)));
        }
        if(objects.sample(sceneDir,current,first)){
            if(test)log<<"object sample "<<current<<" revision "<<revision<<std::endl;
            previous=first-1;invalidateFrameCache();dirty=true;
        }
        if(lines&&display.gpuInk.drawHard&&staticEdgesDirty){
            uploadStaticEdges(display.gpuInk);
            staticEdgesDirty=false;
        }
        if(dirty){pausedSamples=0;begin=start;rendered=0;display.takePresentedFrames();playClockValid=false;lastSubmitValid=false;fgFracStep=0.0;fgPrevScenePos=-1.0;prevRenderScenePos=-1.0;prevRenderFrame=first-1;}
        if(lineWaiting)layer.clear();
        if(!running){
            playClockValid=false;
            lastSubmitValid=false;
            fgPrevScenePos=-1.0;
            prevRenderScenePos=-1.0;
            prevRenderFrame=first-1;
            if(fgWasActive){
                display.flushBurst();
                engine.resetFrameGen();
                fgWasActive=false;
                fgRealFrames=0;
                renderInfo.activeFgMult=1u;
            }
        }
        if(!test&&start>=nextDefaultsCheck&&!renderWindow.progress.active){
            nextDefaultsCheck=start+std::chrono::seconds(1);
            std::error_code ec;
            auto st=std::filesystem::last_write_time(dir/"renderDefaults",ec);
            if(!ec&&st!=renderDefaultsStamp){
                renderDefaultsStamp=st;
                renderWindow.syncMayaDefaults(loadMayaRenderDefaults(dir,w,h,first,last));
            }
            std::error_code ecLut;
            auto stLut=std::filesystem::last_write_time(dir/"viewLut",ecLut);
            if(!ecLut&&stLut!=viewLutStamp){
                viewLutStamp=stLut;
                ViewLut nextLut;
                if(loadViewLutFile(dir/"viewLut",nextLut)){
                    viewLut=std::move(nextLut);
                    display.setViewLut(viewLut);
                    dirty=true;
                    pausedSamples=0;
                }
            }
        }
        // Keep processing edits, cancellation and the transport while a CPU
        // frame is generated. Do not advance playback with substitute lines.
        // Paused edits can still show the responsive GPU draft until settled.
        if(!renderJobPending&&running&&exactLines&&lineWaiting&&lineCount>=0){
            playClockValid=false;
            Sleep(5);
            continue;
        }
        if(!renderJobPending&&!running&&pausedSamples>=int(renderSettings.pausedTargetSamples)){Sleep(16);continue;}
        if(running&&(!playClockValid||playClockRate!=limit)){
            playClockValid=true;
            playOriginTime=start;
            playStepTime=start;
            playOriginFrame=current;
            playScenePos=double(current-first);
            playStepTotal=0;
            playClockRate=limit;
            lastSubmitValid=false;
        }
        auto readFrameSnapshot=[&](int frameNum)->const FrameSnap&{
            for(int i=0;i<2;++i){
                if(frameCache[i].valid&&frameCache[i].frameNum==frameNum){
                    frameCache[i].stamp=++frameCacheTick;
                    return frameCache[i];
                }
            }
            int slot=(!frameCache[0].valid)?0:((!frameCache[1].valid)?1:((frameCache[0].stamp<frameCache[1].stamp)?0:1));
            FrameSnap& s=frameCache[slot];
            s.valid=false;
            objects.sample(sceneDir,frameNum,first);
            auto source=framePath(sceneDir,frameNum);
            if(still && !std::filesystem::exists(source)){
                // Pose, key edits and Undo replace individual frame files, including
                // the first. Unedited instanced frames retain the original packet.
                source=sceneDir/"instanceHold";
                if(!std::filesystem::exists(source))source=framePath(sceneDir,first);
            }
            Stream file(source,true);
            file.vec(s.cameras);
            std::vector<RtxVertex> rawVerts;
            file.vec(rawVerts);
            file.vec(s.inst);
            s.hard.clear();
            if(file.version>=0x52505604)file.vec(s.hard);
            objects.lines(s.hard,s.inst,frameNum-first,true);
            routeEdges(s.hard);
            const auto& layout=layouts.count(frameNum)?layouts.at(frameNum):layouts.at(first);
            if(rawVerts.size()!=layout.size[0]+layout.size[1]+layout.size[2])throw std::runtime_error("Unexpected frame layout");
            if(layouts.size()>1){
                s.stream.assign(counts[0]+counts[1]+counts[2],RtxVertex{});
                for(size_t i=0,a=0,b=0;i<3;a+=layout.size[i],b+=counts[i],++i)
                    std::copy_n(rawVerts.begin()+a,layout.size[i],s.stream.begin()+b+layout.start[i]);
            }else{
                s.stream=std::move(rawVerts);
            }
            objects.vertices(base,s.stream,frameNum-first,s.inst);
            s.frameNum=frameNum;
            s.stamp=++frameCacheTick;
            s.valid=true;
            return s;
        };
        auto loadFrameGeometry=[&](int frameNum,LiveInk* extraInk){
            const FrameSnap& s=readFrameSnapshot(frameNum);
            cameras=s.cameras;
            inst=s.inst;
            if(hardUploadedFrame!=frameNum||extraInk){
                display.gpuInk.uploadHard(display.dev.Get(),s.hard,1);
                if(extraInk)extraInk->uploadHard(display.dev.Get(),s.hard,1);
                hardUploadedFrame=frameNum;
            }
            if(!s.stream.empty())require(engine.updateDynamicVertices(s.stream.data(),UINT(s.stream.size())));
            if(!s.inst.empty())updateInstances(s.inst);
            previous=frameNum;
        };
        if(renderJobPending&&!test){
            renderJobPending=false;
            playing=false;
            display.flushBurst();
            engine.resetFrameGen();
            fgWasActive=false;
            fgRealFrames=0;
            playClockValid=false;

            const RenderJobConfig cfg=renderWindow.config;
            const uint32_t outW=std::clamp(cfg.width,16u,8192u);
            const uint32_t outH=std::clamp(cfg.height,16u,8192u);
            uint32_t intW=outW,intH=outH;
            resolveRenderInternalSize(outW,outH,cfg.scalePct,intW,intH);
            const bool exactJob=lines&&exactLines;
            // Line anti-aliasing is already done by the CPU render settings.
            if(exactJob&&!shading){intW=outW;intH=outH;}
            int rFirst=(cfg.outputMode==0u)?current:std::clamp(cfg.startFrame,first,last);
            int rLast=(cfg.outputMode==0u)?current:std::clamp(cfg.endFrame,first,last);
            if(rLast<rFirst)std::swap(rFirst,rLast);
            const int totalFrames=std::max(1,rLast-rFirst+1);
            const uint32_t targetSpp=std::max(1u,cfg.spp);

            auto& rp=renderWindow.progress;
            rp.active=true;rp.cancelRequested=false;rp.failed=false;rp.completed=false;
            rp.frameIndex=0;rp.totalFrames=totalFrames;rp.timelineFrame=rFirst;
            rp.doneSpp=0;rp.targetSpp=targetSpp;rp.fraction=0.0;
            rp.statusLine=L"Preparing offline render...";
            rp.detailLine=std::to_wstring(outW)+L"x"+std::to_wstring(outH)+(cfg.scalePct>100u?(L" (internal "+std::to_wstring(intW)+L"x"+std::to_wstring(intH)+L")"):L"");
            renderWindow.syncControlsFromConfig();
            renderWindow.refresh();
            statusText=L"RENDER";
            paintBar(hwnd);

            const auto jobStart=Clock::now();
            auto pumpUi=[&](){
                MSG m;
                while(PeekMessageW(&m,nullptr,0,0,PM_REMOVE)){TranslateMessage(&m);DispatchMessageW(&m);}
            };
            auto fmtEta=[&](double frac)->std::wstring{
                if(frac<0.02)return L"";
                double elapsedSec=std::chrono::duration<double>(Clock::now()-jobStart).count();
                int remSec=std::max(0,int(std::llround(elapsedSec*(1.0-frac)/frac)));
                std::wostringstream es;
                es<<L"  ·  ETA "<<std::setw(2)<<std::setfill(L'0')<<(remSec/60)<<L":"<<std::setw(2)<<std::setfill(L'0')<<(remSec%60);
                return es.str();
            };

            Mp4Writer mp4;
            bool mp4Open=false;
            std::filesystem::path mp4Target;
            std::unique_ptr<LiveInk> customInk;
            Path exportLayer;
            auto clearLineRequest=[&](){
                if(exportLayer.empty())return;
                std::error_code ec;
                std::filesystem::remove(dir/"lineRequest",ec);
                std::filesystem::remove(exportLayer,ec);
                std::filesystem::remove(Path(exportLayer.wstring()+L".error"),ec);
                exportLayer.clear();
            };
            auto requestCpuLayer=[&](int frameNum)->Path{
                clearLineRequest();
                static uint64_t token=0;
                ++token;
                exportLayer=dir/("lineResult"+std::to_string(token));
                const Path errorPath=Path(exportLayer.wstring()+L".error");
                std::ofstream request(dir/"lineRequest.tmp");
                request<<token<<" "<<sceneVersion<<" "<<selectedCamera<<" "<<frameNum<<" "<<outW<<" "<<outH;
                request.close();
                if(!request||!MoveFileExW((dir/"lineRequest.tmp").c_str(),(dir/"lineRequest").c_str(),MOVEFILE_REPLACE_EXISTING))
                    throw std::runtime_error("Cannot request F9 lines from Maya");
                rp.statusLine=L"Rendering CPU lines for frame "+std::to_wstring(frameNum);
                renderWindow.refresh();
                const auto deadline=Clock::now()+std::chrono::minutes(2);
                while(!layerReady(exportLayer)){
                    pumpUi();
                    if(rp.cancelRequested||quit||layerReady(dir/"stop")){rp.cancelRequested=true;return {};}
                    if(layerReady(errorPath))throw std::runtime_error("F9 CPU lines failed. See Maya Script Editor.");
                    if(Clock::now()>=deadline)throw std::runtime_error("Timed out waiting for F9 CPU lines from Maya");
                    Sleep(12);
                }
                return exportLayer;
            };
            try{
                if(lines&&!exactJob&&(intW!=w||intH!=h)){
                    customInk=std::make_unique<LiveInk>();
                    customInk->init(display.dev.Get(),intW,intH);
                    auto sPath=dir/("styles"+std::to_string(std::max(1,styleVersion)));
                    if(!customInk->load(sPath))customInk->load(dir/"styles1");
                    if(customInk->drawHard)uploadStaticEdges(*customInk);
                }
                if(cfg.outputMode==1u&&cfg.format==2u){
                    mp4Target=buildFrameOutputPath(cfg.outputPath,rFirst,cfg.padding,cfg.outputMode,cfg.format);
                    mp4.open(mp4Target,outW,outH,sceneRate);
                    mp4Open=true;
                }

                const bool useRrMode=(cfg.denoiseMode==3u)&&renderInfo.dlssRrAvailable;
                const uint32_t effDenoise=useRrMode?3u:(cfg.denoiseMode==3u?2u:cfg.denoiseMode);
                const uint64_t intPixels=uint64_t(intW)*intH;
                const uint32_t maxChunk=(intPixels>4500000ull)?1u:((intPixels>2200000ull)?2u:4u);
                std::vector<uint16_t> rawHdr16f;
                std::vector<float> hdrFloat;
                std::vector<uint8_t> bgra8;
                bool hasPrevCam=false;
                float prevCamFwd[3]{},prevCamPos[3]{};

                for(int fi=0;fi<totalFrames;++fi){
                    pumpUi();
                    if(rp.cancelRequested||quit)break;
                    const int f=rFirst+fi;
                    rp.frameIndex=fi+1;
                    rp.timelineFrame=f;
                    loadFrameGeometry(f,customInk.get());

                    auto camSampleF=[&](auto& table)->const RtxFrameParams&{
                        auto& rows=table.at(selectedCamera);
                        return rows.at(rows.size()==1?0:std::clamp(f-first,0,int(rows.size())-1));
                    };
                    RtxFrameParams fCam=liveCameras.count(selectedCamera)?camSampleF(liveCameras):cameras.at(selectedCamera);
                    const auto& fLens=liveLenses.count(selectedCamera)?camSampleF(liveLenses):fCam;

                    normalizeCameraBasis(fCam);
                    bool cameraCut=!hasPrevCam;
                    if(hasPrevCam){
                        float fwdDot=prevCamFwd[0]*fCam.camFwd[0]+prevCamFwd[1]*fCam.camFwd[1]+prevCamFwd[2]*fCam.camFwd[2];
                        float dx=fCam.camPos[0]-prevCamPos[0],dy=fCam.camPos[1]-prevCamPos[1],dz=fCam.camPos[2]-prevCamPos[2];
                        if(fwdDot<0.90f||(dx*dx+dy*dy+dz*dz)>250000.0f)cameraCut=true;
                    }
                    memcpy(prevCamFwd,fCam.camFwd,sizeof(prevCamFwd));
                    memcpy(prevCamPos,fCam.camPos,sizeof(prevCamPos));
                    hasPrevCam=true;

                    RtxFrameParams rfp=look.params;
                    #define RCAM(field) memcpy(&rfp.field,&fCam.field,sizeof(rfp.field))
                    RCAM(viewProj);RCAM(invViewProj);RCAM(viewMatrix);RCAM(projMatrix);RCAM(invViewProjRel);
                    RCAM(camPos);RCAM(camWorldOrigin);RCAM(camRight);RCAM(camUp);RCAM(camFwd);
                    RCAM(camFovY);RCAM(camNear);RCAM(camFar);
                    #undef RCAM
                    rfp.hasInvViewProjRel=rfp.hasViewProjMatrices=true;
                    rfp.upscaler=0u;
                    rfp.dlssMode=useRrMode?1u:0u; // DLAA 100% for Preview DLSS-RR, Native 100% for OIDN/A-Trous/Off
                    rfp.orbitBoostMode=0u;
                    rfp.inPlayback=false;
                    rfp.inInteraction=false;
                    rfp.fullPlaybackQuality=true;
                    rfp.dlssFgMultiplier=1u;
                    rfp.targetSamples=targetSpp;
                    rfp.indirectClamp=(cfg.fireflyClamp>0.0f)?cfg.fireflyClamp:1e6f;
                    if(cfg.preset==1u){
                        rfp.maxDiffDepth=std::max(rfp.maxDiffDepth,2u);
                        rfp.maxSpecDepth=std::max(rfp.maxSpecDepth,2u);
                        rfp.maxBounces=std::max(rfp.maxBounces,6u);
                        rfp.volFogSamples=std::max(rfp.volFogSamples,6u);
                    }else if(cfg.preset==2u){
                        rfp.maxDiffDepth=std::max(rfp.maxDiffDepth,4u);
                        rfp.maxSpecDepth=std::max(rfp.maxSpecDepth,4u);
                        rfp.maxBounces=std::max(rfp.maxBounces,8u);
                        rfp.volFogSamples=std::max(rfp.volFogSamples,8u);
                    }else if(cfg.preset==3u){
                        rfp.maxDiffDepth=std::max(rfp.maxDiffDepth,6u);
                        rfp.maxSpecDepth=std::max(rfp.maxSpecDepth,6u);
                        rfp.maxBounces=std::max(rfp.maxBounces,12u);
                        rfp.volFogSamples=std::max(rfp.volFogSamples,12u);
                    }

                    const bool wantPhysDof=lensEnabled&&(fLens.dofApertureRadius>1e-5f)&&(fLens.dofFocusDist>1e-4f)&&!lines&&!useRrMode;
                    if(wantPhysDof){
                        rfp.dofApertureRadius=fLens.dofApertureRadius;
                        rfp.dofFocusDist=fLens.dofFocusDist;
                        rfp.dofBlades=fLens.dofBlades;
                        rfp.dofRotationRad=fLens.dofRotationRad;
                        rfp.dofCurvature=fLens.dofCurvature;
                        rfp.dofAspectRatio=fLens.dofAspectRatio;
                    }else{
                        rfp.dofApertureRadius=0.0f;
                        rfp.dofFocusDist=0.0f;
                    }

                    const uint16_t* rColor=nullptr;const float* rDepth=nullptr;const uint16_t* rVol=nullptr;
                    UINT rcw=0,rch=0,rdw=0,rdh=0,rvw=0,rvh=0;
                    RtxInteropFrame rFrame{};

                    if(shading&&useRrMode&&cameraCut){
                        // Prime DLSS-RR temporal history on first frame or after a camera cut.
                        for(int wu=0;wu<3;++wu){
                            pumpUi();
                            if(rp.cancelRequested||quit)break;
                            rfp.sppThisFrame=1u;
                            rfp.forceResetAccum=(wu==0);
                            rfp.enableDenoise=true;
                            rfp.denoiseMode=3u;
                            require(engine.renderFrame(rfp,look.lights,intW,intH,0,0,rColor,rcw,rch,rDepth,rdw,rdh,&rVol,&rvw,&rvh,&rFrame));
                        }
                    }

                    const uint32_t frameTargetSpp=shading?targetSpp:1u;
                    uint32_t doneSpp=0u;
                    while(doneSpp<frameTargetSpp){
                        pumpUi();
                        if(rp.cancelRequested||quit)break;
                        const uint32_t step=std::min(maxChunk,frameTargetSpp-doneSpp);
                        const bool isFirst=(doneSpp==0u)&&!(shading&&useRrMode&&cameraCut);
                        const bool isFinal=(doneSpp+step>=frameTargetSpp);
                        rfp.sppThisFrame=step;
                        rfp.forceResetAccum=isFirst;
                        // Run OIDN High / final denoiser ONLY ONCE on the final chunk for maximum speed!
                        rfp.enableDenoise=shading&&(useRrMode||isFinal)&&(effDenoise!=0u);
                        rfp.denoiseMode=rfp.enableDenoise?effDenoise:0u;
                        require(engine.renderFrame(rfp,look.lights,intW,intH,0,0,rColor,rcw,rch,rDepth,rdw,rdh,&rVol,&rvw,&rvh,&rFrame));
                        doneSpp+=step;
                        rp.doneSpp=doneSpp;
                        rp.fraction=(double(fi)+double(doneSpp)/double(frameTargetSpp))/double(totalFrames);
                        rp.statusLine=L"Rendering Frame "+std::to_wstring(fi+1)+L" / "+std::to_wstring(totalFrames)
                                     +L"  (t="+std::to_wstring(f)+L" · "+std::to_wstring(doneSpp)+L"/"+std::to_wstring(frameTargetSpp)+L" SPP)"+fmtEta(rp.fraction);
                        renderWindow.refresh();
                        shown=f;
                        paintBar(hwnd);
                    }
                    if(rp.cancelRequested||quit)break;

                    if(!rFrame.valid&&(!rColor||!rcw||!rch))
                        throw std::runtime_error("Offline renderer produced no image");

                    std::copy_n(fx.data()+size_t(std::clamp(f-first,0,last-first))*46,46,display.params);
                    Path frameLayer,frameVec;
                    const bool sameCache=inkCamera==selectedCamera&&inkVector==int(vectorLines)&&inkVersion>=0;
                    if(lines&&(exactJob||vectorLines)&&sameCache){
                        Path cand=dir/("ink"+std::to_string(inkVersion))/std::to_string(sharedInk?first:f);
                        if(layerReady(cand)){
                            if(vectorLines)frameVec=cand;
                            else if(outW==w&&outH==h)frameLayer=cand;
                        }
                    }
                    if(exactJob&&frameLayer.empty()){
                        if(sameCache&&sharedInk&&layerReady(exportLayer))frameLayer=exportLayer;
                        else frameLayer=requestCpuLayer(f);
                        if(rp.cancelRequested||quit)break;
                    }
                    if(customInk){
                        if(!frameVec.empty())customInk->loadVectors(display.dev.Get(),frameVec);
                    }else if(!frameVec.empty()){
                        display.gpuInk.loadVectors(display.dev.Get(),frameVec);
                    }

                    RtxFrameParams compCam=rfp;
                    if(wantPhysDof){
                        compCam.dofApertureRadius=0.0f;
                    }else{
                        compCam.dofApertureRadius=lensEnabled?fLens.dofApertureRadius:0.0f;
                        compCam.dofFocusDist=fLens.dofFocusDist;
                        compCam.dofBlades=fLens.dofBlades;
                        compCam.dofRotationRad=fLens.dofRotationRad;
                        compCam.dofCurvature=fLens.dofCurvature;
                        compCam.dofAspectRatio=fLens.dofAspectRatio;
                    }

                    Display::CpuFrame rCpu{rColor,rcw,rch,rDepth,rdw,rdh,rVol,rvw,rvh};
                    const float ssaaScale=float(intW)/float(std::max(outW,1u));
                    const bool transparentBg=!shading&&(cfg.format!=2u);
                    display.compositeOffscreenHdr(engine,rFrame,compCam,f,intW,intH,frameLayer,outW,outH,rCpu,customInk.get(),
                                                  cfg.format==1u,rawHdr16f,ssaaScale,transparentBg);
                    unpackAndResampleHdr(rawHdr16f.data(),intW,intH,outW,outH,hdrFloat);

                    const bool ppTonemapped=(display.params[0]>=0.5f&&display.params[9]>=0.5f&&display.params[10]>=0.5f);
                    const ViewLut* exportLut=(shading&&!ppTonemapped&&viewLut.enabled)?&viewLut:nullptr;
                    auto exportBgra=[&](){
                        if(!exactJob||shading){
                            linearHdrToSrgbBgra8(hdrFloat.data(),outW,outH,acescg,bgra8,exportLut);
                            return;
                        }
                        // Match the line-only viewer's CPU display values. PNG
                        // keeps straight alpha while MP4 has a white background.
                        bgra8.resize(hdrFloat.size());
                        auto byte=[](float c){return uint8_t(std::clamp(c,0.0f,1.0f)*255.0f+0.5f);};
                        for(size_t i=0;i<hdrFloat.size();i+=4){
                            bgra8[i]=byte(hdrFloat[i+2]);bgra8[i+1]=byte(hdrFloat[i+1]);
                            bgra8[i+2]=byte(hdrFloat[i]);bgra8[i+3]=byte(hdrFloat[i+3]);
                        }
                    };
                    if(cfg.format==1u){
                        auto outFile=buildFrameOutputPath(cfg.outputPath,f,cfg.padding,cfg.outputMode,cfg.format);
                        saveExrHalf(outFile,hdrFloat.data(),outW,outH,acescg);
                        rp.lastWrittenFile=outFile;
                    }else if(cfg.format==0u){
                        if(transparentBg){
                            const size_t pxCount=size_t(outW)*outH;
                            for(size_t pi=0;pi<pxCount;++pi){
                                float a=hdrFloat[pi*4u+3u];
                                if(a>1e-5f){
                                    float invA=1.0f/a;
                                    hdrFloat[pi*4u+0u]*=invA;
                                    hdrFloat[pi*4u+1u]*=invA;
                                    hdrFloat[pi*4u+2u]*=invA;
                                }else{
                                    hdrFloat[pi*4u+0u]=hdrFloat[pi*4u+1u]=hdrFloat[pi*4u+2u]=0.0f;
                                }
                            }
                        }
                        exportBgra();
                        auto outFile=buildFrameOutputPath(cfg.outputPath,f,cfg.padding,cfg.outputMode,cfg.format);
                        savePngWic(outFile,bgra8.data(),outW,outH);
                        rp.lastWrittenFile=outFile;
                    }else{
                        exportBgra();
                        mp4.writeFrame(bgra8.data(),outW,outH);
                        rp.lastWrittenFile=mp4Target;
                    }
                }

                if(mp4Open){
                    mp4.close(!rp.cancelRequested&&!quit);
                    mp4Open=false;
                }
                const double totalSec=std::chrono::duration<double>(Clock::now()-jobStart).count();
                if(rp.cancelRequested||quit){
                    rp.statusLine=L"Render cancelled";
                    rp.detailLine=L"Stopped by user";
                }else{
                    rp.completed=true;
                    rp.fraction=1.0;
                    std::wostringstream doneMsg;
                    doneMsg<<L"Completed "<<totalFrames<<(totalFrames==1?L" frame":L" frames")
                           <<L" in "<<std::fixed<<std::setprecision(1)<<totalSec<<L" s";
                    rp.statusLine=doneMsg.str();
                    rp.detailLine=rp.lastWrittenFile.wstring();
                }
            }catch(const std::exception& ex){
                if(mp4Open){try{mp4.close(false);}catch(...){} mp4Open=false;}
                rp.failed=true;
                rp.statusLine=L"Render failed";
                rp.detailLine=utf8ToWideSettings(ex.what());
                log<<"RENDER ERROR "<<ex.what()<<std::endl;
            }
            clearLineRequest();
            display.releaseOffscreen();
            customInk.reset();
            rp.active=false;
            rp.cancelRequested=false;
            renderWindow.syncControlsFromConfig();
            renderWindow.refresh();
            statusText=L"LIVE";
            engine.resetAccumulation();
            previous=first-1;
            dirty=true;
            paintBar(hwnd);
            continue;
        }
        const int span=std::max(1,last-first+1);
        const int fgMax=supportedFgMaxMult(renderSettings.upscaler,&renderInfo);
        const bool canSubFrame=running&&!test&&!still&&span>=2&&!(lines&&(exactLines||vectorLines));
        uint32_t fgMult=1u;
        if(running&&renderSettings.frameGenMode!=0u&&fgMax>=2&&w>=64u&&h>=64u){
            if(renderSettings.frameGenMode>=2u){
                fgMult=std::clamp(renderSettings.frameGenMode,2u,uint32_t(fgMax));
            }else{
                // When continuous sub-frame rendering is active, base Auto FG on raw GPU capability (emaWorkMs)
                // so fast GPUs pick higher real base FPS + lower FG mult (e.g. 72x2=144Hz) for game-like smoothness!
                const double periodMs=(limit>0.0&&!canSubFrame)?std::max(1000.0/limit,emaWorkMs):std::max(emaWorkMs,4.0);
                const double realFps=1000.0/std::max(periodMs,1.0);
                const double targetHz=std::clamp(renderInfo.displayHz,60.0,360.0);
                uint32_t desired=1u;
                const double engageThresh=(fgAutoCur>=2u)?(targetHz*1.06):(targetHz*0.92);
                if(realFps<engageThresh){
                    int raw=int(std::floor(targetHz/std::max(realFps,1.0)+0.25));
                    desired=uint32_t(std::clamp(raw,2,fgMax));
                }
                if(fgRealFrames<=2u){fgAutoCur=fgAutoCand=desired;fgAutoFrames=0u;}
                else if(desired==fgAutoCur){fgAutoFrames=0u;}
                else{
                    if(desired==fgAutoCand)++fgAutoFrames;
                    else{fgAutoCand=desired;fgAutoFrames=1u;}
                    if(fgAutoFrames>=8u){fgAutoCur=desired;fgAutoFrames=0u;}
                }
                fgMult=std::min(fgAutoCur,uint32_t(fgMax));
            }
        }
        const bool wantDlssFgNow=running&&(renderSettings.upscaler==0u)&&(fgMult>=2u)&&renderInfo.dlssFgAvailable;
        const bool wantFsrFgNow=running&&(renderSettings.upscaler==1u)&&(fgMult>=2u)&&renderInfo.fsrFgAvailable;
        const bool anyFgNow=wantDlssFgNow||wantFsrFgNow;
        // Keep continuous sub-frame playback active whenever Frame Gen is enabled (including Auto at 1x native 144Hz),
        // so fast GPUs stay locked at monitor refresh rate instead of collapsing back down to 24 FPS!
        const bool smoothSubFrame=canSubFrame&&(renderSettings.frameGenMode!=0u);
        if(!anyFgNow&&fgWasActive){
            display.flushBurst();
            engine.resetFrameGen();
            fgWasActive=false;
            fgRealFrames=0;
            fgPrevScenePos=-1.0;
            lastSubmitValid=false;
        }
        if(running&&playSubActive!=smoothSubFrame){
            playSubActive=smoothSubFrame;
            playOriginTime=start;
            playStepTime=start;
            playOriginFrame=current;
            playScenePos=double(current-first);
            playStepTotal=0;
            lastSubmitValid=false;
        }
        float subAlpha=0.0f;
        int subF0=current,subF1=current;
        RtxFrameParams cam0{},cam1{},lens0{},lens1{};
        if(smoothSubFrame){
            subF0=first+std::clamp(int(std::floor(playScenePos)),0,span-1);
            subF1=std::min(subF0+1,last);
            subAlpha=(subF0<last)?float(std::clamp(playScenePos-double(subF0-first),0.0,1.0)):0.0f;
            current=subF0;
            if(subAlpha<=1e-4f){
                if(current!=previous)loadFrameGeometry(current,nullptr);
                auto cameraSample=[&](auto& table,int f)->const RtxFrameParams&{
                    auto& rows=table.at(selectedCamera);
                    return rows.at(rows.size()==1?0:std::clamp(f-first,0,int(rows.size())-1));
                };
                cam=liveCameras.count(selectedCamera)?cameraSample(liveCameras,subF0):cameras.at(selectedCamera);
                lens0=liveLenses.count(selectedCamera)?cameraSample(liveLenses,subF0):cam;
            }else{
                const FrameSnap& s0=readFrameSnapshot(subF0);
                const FrameSnap& s1=readFrameSnapshot(subF1);
                if(hardUploadedFrame!=subF0){
                    display.gpuInk.uploadHard(display.dev.Get(),s0.hard,1);
                    hardUploadedFrame=subF0;
                }
                if(!s0.stream.empty()){
                    if(s0.stream.size()==s1.stream.size()){
                        interpolateVertices(s0.stream,s1.stream,subAlpha,interpVerts);
                        require(engine.updateDynamicVertices(interpVerts.data(),UINT(interpVerts.size())));
                    }else{
                        require(engine.updateDynamicVertices(s0.stream.data(),UINT(s0.stream.size())));
                    }
                }
                if(!s0.inst.empty()){
                    interpolateInstances(s0.inst,s1.inst,subAlpha,interpInst);
                    updateInstances(interpInst);
                }
                previous=first-1; // Ensure pausing immediately loads exact integer frame geometry
                auto cameraSample=[&](auto& table,int f)->const RtxFrameParams&{
                    auto& rows=table.at(selectedCamera);
                    return rows.at(rows.size()==1?0:std::clamp(f-first,0,int(rows.size())-1));
                };
                cam0=liveCameras.count(selectedCamera)?cameraSample(liveCameras,subF0):s0.cameras.at(selectedCamera);
                cam1=liveCameras.count(selectedCamera)?cameraSample(liveCameras,subF1):s1.cameras.at(selectedCamera);
                cam=interpolateCameraParams(cam0,cam1,subAlpha);
                lens0=liveLenses.count(selectedCamera)?cameraSample(liveLenses,subF0):cam0;
                lens1=liveLenses.count(selectedCamera)?cameraSample(liveLenses,subF1):cam1;
                lens0=interpolateCameraParams(lens0,lens1,subAlpha);
            }
        }else{
            if(current!=previous){
                loadFrameGeometry(current,nullptr);
            }
            auto cameraSample=[&](auto& table)->const RtxFrameParams&{
                auto& rows=table.at(selectedCamera);
                return rows.at(rows.size()==1?0:current-first);
            };
            cam=liveCameras.count(selectedCamera)?cameraSample(liveCameras):cameras.at(selectedCamera);
            lens0=liveLenses.count(selectedCamera)?cameraSample(liveLenses):cam;
        }
        const auto& lens=lens0;
        auto fp=look.params;
        #define CAMERA(field) memcpy(&fp.field,&cam.field,sizeof(fp.field))
        CAMERA(viewProj);CAMERA(invViewProj);CAMERA(viewMatrix);CAMERA(projMatrix);CAMERA(invViewProjRel);
        CAMERA(camPos);CAMERA(camWorldOrigin);CAMERA(camRight);CAMERA(camUp);CAMERA(camFwd);
        // The display pass needs sharp depth and colour, even with lines enabled.
        fp.dofApertureRadius=0;fp.dofFocusDist=0;
        CAMERA(camFovY);CAMERA(camNear);CAMERA(camFar);
        #undef CAMERA
        normalizeCameraBasis(fp);
        fp.hasInvViewProjRel=fp.hasViewProjMatrices=true;
        const uint32_t remainingPaused=(pausedSamples<int(renderSettings.pausedTargetSamples))
            ?(renderSettings.pausedTargetSamples-uint32_t(pausedSamples)):1u;
        const uint32_t stepSpp=running
            ?std::max(1u,renderSettings.sppThisFrame)
            :std::max(1u,std::min(renderSettings.sppThisFrame,remainingPaused));
        fp.sppThisFrame=stepSpp;
        fp.upscaler=renderSettings.upscaler;
        fp.dlssMode=renderSettings.dlssMode;
        fp.enableDenoise=(renderSettings.denoiseMode!=0u);
        fp.denoiseMode=renderSettings.denoiseMode;
        fp.orbitBoostMode=0;
        fp.targetSamples=renderSettings.pausedTargetSamples;
        const int fgMaxStep=std::max(12,int(std::ceil(std::max(sceneRate,24.0)*1.25)));
        const double curScenePos=smoothSubFrame?playScenePos:double(current-first);
        const double fgSceneDelta=curScenePos-fgPrevScenePos;
        const double renderSceneDelta=curScenePos-prevRenderScenePos;
        const bool fgContinuousForward=smoothSubFrame
            ?(fgPrevScenePos>=0.0&&fgSceneDelta>1e-4&&fgSceneDelta<=double(fgMaxStep))
            :((current-fgPrevFrame)>=1&&(current-fgPrevFrame)<=fgMaxStep);
        const bool fgReset=anyFgNow&&(!fgWasActive||dirty||!fgContinuousForward||(selectedCamera!=fgPrevCamera)||(fgMult!=fgPrevMult)||(renderSettings.upscaler!=fgPrevUpscaler));
        // Preserve DLSS-RR / DLSS-SR / Volumetric Fog temporal history across continuous playback frames!
        // Only hard-reset temporal history on discontinuities (loop wrap, camera switch, seek, settings reset).
        const bool continuousPlayback=running&&!dirty&&(selectedCamera==prevRenderCamera)&&
            (smoothSubFrame?(prevRenderScenePos>=0.0&&renderSceneDelta>1e-4&&renderSceneDelta<=double(fgMaxStep))
                           :(prevRenderFrame>=first&&(current-prevRenderFrame)>=1&&(current-prevRenderFrame)<=fgMaxStep));
        if(continuousPlayback){
            engine.resetSamplesOnly();
            fp.forceResetAccum=false;
        }else{
            fp.forceResetAccum=running||dirty;
        }
        fp.inPlayback=running;
        fp.inInteraction=running;
        fp.fullPlaybackQuality=running?renderSettings.fullPlaybackQuality:true;
        // Post-Composite DLSS-G runs AFTER Display composites volFog + pencil lines + DOF + post-process!
        // A generated subframe has no CPU stroke sample of its own. Use
        // the same per-frame ink for it and the real frame, without
        // interpolating brush coverage through DLSS motion vectors.
        const bool usePostCompositeDlssFg=wantDlssFgNow&&!test&&!(lines&&exactLines)&&(renderSettings.denoiseMode!=2u)&&engine.isZeroCopyInteropSupported();
        fp.dlssFgMultiplier=(wantDlssFgNow&&!usePostCompositeDlssFg)?fgMult:1u;
        fp.dlssFgReset=fgReset;
        const double estFgMs=emaCycleInit?emaCycleMs:((limit>0.0)?std::max(1000.0/limit,emaWorkMs):emaWorkMs);
        fp.fgFrameTimeMs=float(std::clamp(estFgMs,4.0,500.0));
        fp.fgUseSceneMotion=wantFsrFgNow||usePostCompositeDlssFg;
        renderInfo.activeFgMult=anyFgNow?fgMult:1u;
        const uint16_t* color=nullptr;const float* depth=nullptr;const uint16_t* volFog=nullptr;
        UINT cw=0,ch=0,dw=0,dh=0,vw=0,vh=0;
        RtxInteropFrame frame{};
        auto measure=Clock::now();
        Path image,vectorFile;
        bool vectorReady=false;
        if(vectorLines){vectorFile=layer;layer.clear();}
        if(compareInk)vectorFile=dir/("vectors"+std::to_string(current));
            require(engine.renderFrame(fp,look.lights,w,h,0,0,color,cw,ch,depth,dw,dh,&volFog,&vw,&vh,wantFsrFgNow?nullptr:&frame));
            if(!frame.valid&&(!color||!cw||!ch))throw std::runtime_error("DX12 rendered surface unavailable");
            bool fsrFgProduced=false;
            if(wantFsrFgNow&&color&&depth&&cw==w&&ch==h&&dw>0u&&dh>0u){
                const float* depthForFg=depth;
                if(dw!=w||dh!=h){
                    fsrFgDepth.resize(size_t(w)*h);
                    for(UINT y=0;y<h;++y){
                        UINT sy=std::min(dh-1u,UINT((uint64_t(y)*dh)/h));
                        const float* srcRow=depth+size_t(sy)*dw;
                        float* dstRow=fsrFgDepth.data()+size_t(y)*w;
                        for(UINT x=0;x<w;++x){
                            UINT sx=std::min(dw-1u,UINT((uint64_t(x)*dw)/w));
                            dstRow[x]=std::min(srcRow[sx],1.0f);
                        }
                    }
                    depthForFg=fsrFgDepth.data();
                }else{
                    fsrFgDepth.resize(size_t(w)*h);
                    for(size_t k=0;k<size_t(w)*h;++k)fsrFgDepth[k]=std::min(depth[k],1.0f);
                    depthForFg=fsrFgDepth.data();
                }
                fsrFgProduced=engine.evaluateExternalFrameGen(color,depthForFg,w,h,fp,fgReset)&&engine.generatedFrameCount()>0u;
            }
            if(running&&anyFgNow)++fgRealFrames;
            renderInfo.renderW=dw;renderInfo.renderH=dh;
            renderInfo.displayW=cw;renderInfo.displayH=ch;
            renderInfo.accumSamples=engine.sampleCount();
            renderInfo.usedCpuFallback=!frame.valid;
            const bool converged = !running && pausedSamples + int(stepSpp) >= int(renderSettings.pausedTargetSamples);
            if(test && (!captureConverged || converged) && (compareExact||current==first||current==180||current==last)){
                auto path=dir/((vectorLines?std::string("vector_"):lines?std::string("lines_"):std::string())+(selectedCamera?"cam"+std::to_string(selectedCamera)+"_":std::string())+std::to_string(revision)+"_fx"+std::to_string(fxVersion)+"_"+std::to_string(current)+".rgba");
                if(!std::filesystem::exists(path))image=path;
            }
            std::copy_n(fx.data()+size_t(current-first)*46,46,display.params);
            if(test&&lines&&exactLines&&!layerReady(layer))image.clear();

            vectorReady=display.gpuInk.loadVectors(display.dev.Get(),vectorFile);
            if(test&&vectorReady&&display.gpuInk.changedBytes)log<<"ink upload "<<display.gpuInk.changedBytes<<" total "<<display.gpuInk.previous.size()<<std::endl;
            if(lines&&vectorLines&&!vectorReady&&!compareInk&&!lineWaiting&&!running)dirty=true;
            if(test&&vectorLines&&!vectorReady)image.clear();
            fp.dofApertureRadius=lensEnabled?lens.dofApertureRadius:0;
            fp.dofFocusDist=lens.dofFocusDist;
            fp.dofBlades=lens.dofBlades;fp.dofRotationRad=lens.dofRotationRad;
            fp.dofCurvature=lens.dofCurvature;fp.dofAspectRatio=lens.dofAspectRatio;
            if(test&&!image.empty())log<<"display lens "<<fp.dofFocusDist<<" "<<fp.dofApertureRadius
                <<" depth "<<bool(frame.depth.ntHandle)<<" pre "<<display.beforeFx<<" lines "<<lines<<std::endl;
            Display::CpuFrame cpuFrame{color,cw,ch,depth,dw,dh,volFog,vw,vh};
            auto updateTimingEma=[&](double workMs,Clock::time_point nowTp){
                const double cwMs=std::clamp(workMs,1.0,2000.0);
                if(!emaWorkInit){emaWorkMs=cwMs;emaWorkInit=true;}
                else{
                    const double alpha=(cwMs>emaWorkMs*1.5||cwMs<emaWorkMs*0.6)?0.50:0.30;
                    emaWorkMs=emaWorkMs*(1.0-alpha)+cwMs*alpha;
                }
                if(lastSubmitValid){
                    const double wallMs=std::clamp(std::chrono::duration<double,std::milli>(nowTp-lastSubmitTime).count(),1.0,2000.0);
                    if(!emaCycleInit){emaCycleMs=wallMs;emaCycleInit=true;}
                    else{
                        const double alpha=(wallMs>emaCycleMs*1.5||wallMs<emaCycleMs*0.6)?0.50:0.30;
                        emaCycleMs=emaCycleMs*(1.0-alpha)+wallMs*alpha;
                    }
                }else{
                    const double targetHz=std::clamp(renderInfo.displayHz,60.0,360.0);
                    const double floorMs=(limit>0.0)?(smoothSubFrame?std::min(1000.0/limit,1000.0*double(fgMult)/targetHz):(1000.0/limit)):0.0;
                    emaCycleMs=std::max(floorMs,cwMs);
                    emaCycleInit=true;
                }
                lastSubmitTime=nowTp;
                lastSubmitValid=true;
            };
            const double targetHzNow=std::clamp(renderInfo.displayHz,60.0,360.0);
            const double minRealSecNow=(limit>0.0)?(smoothSubFrame?std::min(1.0/limit,double(fgMult)/targetHzNow):(1.0/limit)):0.0;
            if(usePostCompositeDlssFg&&frame.valid&&running){
                // 1. Composite color + volFog + pencil lines + DOF + bloom + grade ONCE into bottom-up Linear HDR fgCompTex (async).
                display.present(engine,frame,fp,current,layer,{},cpuFrame,-1,false,nullptr,true);
                // 2. Run DLSS-G Multi-Frame Generation directly on the FINAL composited image with exact DXR motion vectors & depth (async).
                engine.evaluateViewerCompositedFrameGen(display.fgCompTex.Get(),w,h,fp,fgMult,fgReset,frame);
                const uint32_t zcGenCount=std::min(frame.fgGenCount,kRtxFgMaxGenFrames);
                if(zcGenCount>0u){
                    const uint32_t burstCount=zcGenCount+1u;
                    const int bank=display.acquireWriteBank(burstCount);
                    // 3. Finalize all generated + real frames (flip + ViewLUT/sRGB + per-subframe grain) in ONE command list + ONE GPU wait!
                    display.finalizeFrameGenBurst(engine,frame,bank,zcGenCount,current);
                    const auto submitNow=Clock::now();
                    updateTimingEma(std::chrono::duration<double,std::milli>(submitNow-start).count(),submitNow);
                    const double basePeriod=std::max(minRealSecNow,emaCycleMs*0.001);
                    const double intervalSec=(basePeriod*0.985)/double(burstCount);
                    display.submitBurst(bank,burstCount,intervalSec);
                }else{
                    display.finalizeFrameGenBurst(engine,frame,-1,0u,current);
                    const auto submitNow=Clock::now();
                    updateTimingEma(std::chrono::duration<double,std::milli>(submitNow-start).count(),submitNow);
                }
            }else{
                const uint32_t zcGenCount=(wantDlssFgNow&&frame.valid)?std::min(frame.fgGenCount,kRtxFgMaxGenFrames):0u;
                const uint32_t cpuGenCount=(!frame.valid&&(wantDlssFgNow||fsrFgProduced))?std::min(engine.generatedFrameCount(),kRtxFgMaxGenFrames):0u;
                const uint32_t totalGen=zcGenCount?zcGenCount:cpuGenCount;
                if(totalGen>0u&&running&&!test){
                    const uint32_t burstCount=totalGen+1u;
                    const int bank=display.acquireWriteBank(burstCount);
                    for(uint32_t gi=0u;gi<totalGen;++gi){
                        ID3D12Resource* slotTex=display.burstBanks[bank].tex[gi].Get();
                        if(zcGenCount){
                            display.present(engine,frame,fp,current,layer,{},cpuFrame,int(gi),gi>0u,slotTex);
                        }else{
                            UINT gw=0u,gh=0u;
                            const uint16_t* gp=engine.getGeneratedFrame(gi,gw,gh);
                            Display::CpuFrame genCpu=(gp&&gw>0u&&gh>0u)?Display::CpuFrame{gp,gw,gh,depth,dw,dh,volFog,vw,vh}:cpuFrame;
                            display.present(engine,frame,fp,current,layer,{},genCpu,-1,gi>0u,slotTex);
                        }
                    }
                    display.present(engine,frame,fp,current,layer,image,cpuFrame,-1,true,display.burstBanks[bank].tex[totalGen].Get());
                    const auto submitNow=Clock::now();
                    updateTimingEma(std::chrono::duration<double,std::milli>(submitNow-start).count(),submitNow);
                    const double basePeriod=std::max(minRealSecNow,emaCycleMs*0.001);
                    const double intervalSec=(basePeriod*0.985)/double(burstCount);
                    display.submitBurst(bank,burstCount,intervalSec);
                }else{
                    display.present(engine,frame,fp,current,layer,image,cpuFrame,-1,false,nullptr);
                    if(running){
                        const auto submitNow=Clock::now();
                        updateTimingEma(std::chrono::duration<double,std::milli>(submitNow-start).count(),submitNow);
                    }
                }
            }
            if(running){
                prevRenderFrame=current;
                prevRenderCamera=selectedCamera;
                prevRenderScenePos=curScenePos;
            }
            if(anyFgNow){
                fgWasActive=true;
                fgPrevFrame=current;
                fgPrevScenePos=curScenePos;
                fgPrevCamera=selectedCamera;
                fgPrevMult=fgMult;
                fgPrevUpscaler=renderSettings.upscaler;
            }
        if(test && presentedRevision!=revision){
            presentedRevision=revision;
            log<<"look presented "<<revision<<" frame "<<current<<" us "<<std::chrono::duration_cast<std::chrono::microseconds>(
                std::chrono::system_clock::now().time_since_epoch()).count()<<std::endl;
        }
        if(test&&vectorReady){
            static int measured=-1;
            if(measured!=inkVersion){
                measured=inkVersion;
                log<<"ink presented "<<measured<<" "<<std::chrono::duration_cast<std::chrono::microseconds>(
                    std::chrono::system_clock::now().time_since_epoch()).count()<<std::endl;
            }
        }
        if(captureConverged&&!image.empty())log<<"Captured samples "<<engine.sampleCount()<<std::endl;
        if(test&&lines&&!image.empty())log<<"GPU line frame "<<current<<" present_ms "<<std::chrono::duration<double,std::milli>(Clock::now()-measure).count()<<std::endl;
        shown=current;
        auto end=Clock::now();
        if(running){
            if(test && end-start>std::chrono::milliseconds(33))
                log<<"slow frame "<<current<<" ms "<<std::chrono::duration<double,std::milli>(end-start).count()<<" revision "<<revision<<std::endl;
            rendered+=int(display.takePresentedFrames());
            if(current==first){loop=start;if(test)log<<engine.dlssStatusString()<<std::endl;}
            if(test&&current==last)log<<"loop "<<(last-first+1)/std::chrono::duration<double>(end-loop).count()<<" fps revision "<<revision<<std::endl;
            if(end-begin>=std::chrono::milliseconds(500)){
                fps=rendered/std::chrono::duration<double>(end-begin).count();begin=end;rendered=0;
                if(report++<60)log<<"present "<<fps<<" fps revision "<<revision<<std::endl;
            }
        }else pausedSamples+=shading?int(stepSpp):int(renderSettings.pausedTargetSamples);
        std::wostringstream title;
        title<<L"ReaPencil Live   |   "<<current<<L" / "<<last<<L"    "<<std::fixed<<std::setprecision(1)<<fps
             <<L" fps   |   Space "<<(playing?L"Pause":L"Play")<<L"   ·   S Shading   ·   L Line   ·   C Camera   ·   D/F Step   ·   F2 Settings   ·   F9 Render   ·   "<<(limit?L"Scene FPS":L"Uncapped");
        static std::wstring lastTitle;
        if(title.str()!=lastTitle){
            lastTitle=title.str();
            SetWindowTextW(hwnd,lastTitle.c_str());
        }
        dirty=false;
        if(running){
            if((compareInk||compareExact)&&current==last)break;
            if(smoothSubFrame){
                const double subLoopSpan=double(std::max(1,span-1));
                if(limit>0.0){
                    // Pace real sub-frames up to displayHz/fgMult (exact 144Hz alignment on 144Hz monitors!)
                    // while advancing continuous scene time at exact 1.00x Scene FPS speed (zero +1/+2 rubber-banding!).
                    const auto nextRealAt=start+std::chrono::duration_cast<Clock::duration>(std::chrono::duration<double>(minRealSecNow));
                    waitUntilInterruptible(nextRealAt);
                    const double elapsedSec=std::chrono::duration<double>(Clock::now()-playOriginTime).count();
                    double rawPos=double(playOriginFrame-first)+elapsedSec*limit;
                    playScenePos=std::fmod(rawPos,subLoopSpan);
                    if(playScenePos<0.0)playScenePos+=subLoopSpan;
                    current=first+std::clamp(int(std::floor(playScenePos)),0,span-1);
                }else{
                    const auto nowStep=Clock::now();
                    const double frameWallSec=std::clamp(std::chrono::duration<double>(nowStep-playStepTime).count(),0.001,2.0);
                    playStepTime=nowStep;
                    const double rawStep=std::max(1.0,frameWallSec*sceneRate);
                    const double step=std::min(rawStep,double(fgMaxStep));
                    playScenePos=std::fmod(playScenePos+step,subLoopSpan);
                    if(playScenePos<0.0)playScenePos+=subLoopSpan;
                    current=first+std::clamp(int(std::floor(playScenePos)),0,span-1);
                }
            }else if(limit>0.0){
                const double elapsedSec=std::chrono::duration<double>(Clock::now()-playOriginTime).count();
                const int64_t targetOffset=int64_t(std::floor(elapsedSec*limit));
                const int64_t originOffset=int64_t(playOriginFrame-first);
                if(targetOffset>playStepTotal){
                    playStepTotal=targetOffset;
                    current=first+int((originOffset+playStepTotal)%span);
                }else{
                    ++playStepTotal;
                    current=first+int((originOffset+playStepTotal)%span);
                    const auto nextFrameAt=playOriginTime+std::chrono::duration<double>(double(playStepTotal)/limit);
                    waitUntilInterruptible(nextFrameAt);
                }
                playScenePos=double(current-first);
            }else if(!test&&anyFgNow&&sceneRate>0.0){
                const auto nowStep=Clock::now();
                const double frameWallSec=std::clamp(std::chrono::duration<double>(nowStep-playStepTime).count(),0.001,2.0);
                playStepTime=nowStep;
                fgFracStep+=std::max(1.0,frameWallSec*sceneRate);
                const int step=std::clamp(int(std::floor(fgFracStep)),1,fgMaxStep);
                fgFracStep=std::max(0.0,fgFracStep-double(step));
                current=first+((current-first+step)%span);
                playScenePos=double(current-first);
            }else{
                playStepTime=Clock::now();
                fgFracStep=0.0;
                current=current==last?first:current+1;
                playScenePos=double(current-first);
            }
        }
    }
    renderWindow.destroy();
    settingsWindow.destroy();
    DestroyWindow(hwnd);
}

int WINAPI wWinMain(HINSTANCE app,HINSTANCE,PWSTR,int){
    SetProcessDPIAware();
    int n=0;
    auto args=CommandLineToArgvW(GetCommandLineW(),&n);
    if(n<7)return 2;
    Path dir=args[1];
    std::ofstream log(dir/"viewer.log");
    try{
        current=first=std::stoi(args[2]);last=std::stoi(args[3]);
        UINT w=std::stoul(args[4]),h=std::stoul(args[5]);
        sceneRate=std::stod(args[6]);
        if(!w||!h||w>16384||h>16384||last<first||last>10000000)return 2;
        bool test=false,acescg=false,english=false,testNative=false;
        for(int i=7;i<n;++i){
            if(!wcscmp(args[i],L"compareInk"))compareInk=lines=test=true;
            if(!wcscmp(args[i],L"compareExact")){
                compareExact=exactLines=lines=test=true;
                shading=false;
            }
            if(!wcscmp(args[i],L"test"))test=true;
            if(!wcscmp(args[i],L"testNative"))testNative=test=true;
            if(!wcscmp(args[i],L"acescg"))acescg=true;
            if(!wcscmp(args[i],L"en"))english=true;
        }
        LocalFree(args);
        // Legacy comparison tools pass compareInk for every line mode.
        // Explicit vectors always win over a stale cached exact pass.
        if(compareInk&&!std::filesystem::exists(dir/("vectors"+std::to_string(first)))){
            int mode=0;
            if(readState(dir/"lineMode")>>mode&&mode==2&&std::filesystem::exists(dir/"inkState")){
                compareInk=false;
                compareExact=exactLines=true;
                shading=false;
            }
        }
        ShaderProgress::configure(test ? ShaderProgress::Language::Off :
            english ? ShaderProgress::Language::English : ShaderProgress::Language::Korean);
        run(app,dir,w,h,test,acescg,testNative,log);
        return 0;
    }catch(const std::exception& e){log<<"ERROR "<<e.what()<<std::endl;return 1;}
}
