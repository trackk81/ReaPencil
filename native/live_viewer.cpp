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
static bool compareInk=false;
static bool playing=true,dirty=true,quit=false;
static int current,first,last;
static double limit=0,sceneRate;
#include "live_controls.h"
static LRESULT CALLBACK windowProc(HWND h,UINT msg,WPARAM key,LPARAM l){
    if(msg==WM_GETMINMAXINFO){auto m=(MINMAXINFO*)l;m->ptMinTrackSize={792,350};return 0;}
    if(msg==WM_SIZE){placeViewport(h);paintBar(h);return 0;}
    if(msg==WM_PAINT){PAINTSTRUCT ps;auto dc=BeginPaint(h,&ps);drawBar(h,dc);EndPaint(h,&ps);return 0;}
    if(msg==WM_CLOSE){quit=true;return 0;}
    if(msg==WM_KEYDOWN){
        if(key==VK_SPACE)playing=!playing;
        if(key==VK_HOME){playing=false;current=first;}
        if(key==VK_LEFT||key==VK_RIGHT||key=='D'||key=='F'){
            // Playback has already advanced current to the next render.
            int from=playing?shown:current;
            playing=false;
            current=std::clamp(from+((key==VK_RIGHT||key=='F')?1:-1),first,last);
        }
        if(key=='L')lines=!lines;
        if(key=='V'&&!(l&(1LL<<30))){exactLines=false;vectorLines=requiredLineMode==1||!vectorLines;lines=true;}
        if(key=='C'&&!cameraNames.empty())selectedCamera=(selectedCamera+1)%int(cameraNames.size());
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
                POINT pt{x,short(HIWORD(l))};
                if(PtInRect(&imageArea,pt)){videoSeek=seeking=true;SetCapture(h);}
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
static void run(HINSTANCE app,Path dir,UINT w,UINT h,bool test,bool acescg,std::ofstream& log){
    sessionDir=dir;shown=current;renderAspect=double(w)/h;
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
    WNDCLASSW wc{};
    wc.hbrBackground=(HBRUSH)GetStockObject(BLACK_BRUSH);
    wc.lpfnWndProc=windowProc;wc.hInstance=app;wc.lpszClassName=L"ReaPencilLive";wc.hCursor=LoadCursor(nullptr,IDC_ARROW);
    RegisterClassW(&wc);
    float scale=std::min({1.f,0.8f*GetSystemMetrics(SM_CXSCREEN)/w,0.8f*GetSystemMetrics(SM_CYSCREEN)/h});
    RECT size={0,0,std::max(790L,LONG(w*scale)),LONG(h*scale)+barHeight};
    AdjustWindowRect(&size,WS_OVERLAPPEDWINDOW,FALSE);
    HWND hwnd=CreateWindowW(wc.lpszClassName,L"ReaPencil Live  |  Loading DX12",WS_OVERLAPPEDWINDOW|WS_CLIPCHILDREN,
        CW_USEDEFAULT,CW_USEDEFAULT,size.right-size.left,size.bottom-size.top,nullptr,nullptr,app,nullptr);
    if(!hwnd)throw std::runtime_error("Window creation failed");
    viewport=CreateWindowW(L"STATIC",nullptr,WS_CHILD|WS_VISIBLE|WS_DISABLED,0,0,w,h,hwnd,nullptr,app,nullptr);
    placeViewport(hwnd);
    if(!test){ShowWindow(hwnd,SW_SHOW);UpdateWindow(hwnd);}
    wchar_t exe[32768];GetModuleFileNameW(nullptr,exe,32768);
    log<<"starting DX12"<<std::endl;
    RtxEngine engine;
    auto require=[&](bool ok){if(!ok)throw std::runtime_error("Renderer: "+engine.lastError());};
    auto pending=std::async(std::launch::async,[&]{
        return engine.initialize((Path(exe).parent_path().parent_path().parent_path()/"scripts/reatoon/shaders").u8string());
    });
    auto loading=Clock::now();
    while(pending.wait_for(std::chrono::milliseconds(80))!=std::future_status::ready){
        MSG event;
        while(PeekMessageW(&event,nullptr,0,0,PM_REMOVE)){TranslateMessage(&event);DispatchMessageW(&event);}
        if(quit||std::filesystem::exists(dir/"stop"))ExitProcess(0);
        auto seconds=std::chrono::duration_cast<std::chrono::seconds>(Clock::now()-loading).count();
        auto title=L"ReaPencil Live   |   Preparing DX12 shaders   "+std::to_wstring(seconds)+L" s   |   Esc  Cancel";
        SetWindowTextW(hwnd,title.c_str());
    }
    require(pending.get());
    log<<"engine initialized ms "<<std::chrono::duration_cast<std::chrono::milliseconds>(Clock::now()-loading).count()<<std::endl;
    Display display(viewport,engine,w,h);
    display.acescg=acescg;
    RtxSceneUpload base;
    Path sceneDir=dir;
    int sceneVersion=0;
    std::map<int,Layout> layouts;
    std::vector<HardEdge> hard;
    size_t counts[3]{};
    std::vector<RtxVertex> combined,verts;
    std::vector<RtxInstanceDesc> inst;
    ObjectEdits objects;
    auto loadGeometry=[&](){
        layouts.clear();
        hard.clear();
        base=RtxSceneUpload{};
        Stream(sceneDir/"base",true).base(base);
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
        if(std::filesystem::exists(sceneDir/"hardStatic")){
            Stream fixed(sceneDir/"hardStatic",true);
            fixed.vec(hard);
        }
        objects=ObjectEdits{};
        objects.index(base);
        objects.fixed=hard;
        display.gpuInk.uploadHard(display.dev.Get(),hard,0);
        hard.clear();
        counts[0]=base.dynGroupBoth.vertices.size();
        counts[1]=base.dynGroupShadowOnly.vertices.size();
        counts[2]=base.dynGroupPrimaryOnly.vertices.size();
        for(int i=0;i<3;++i)objects.original[i]=counts[i];
        combined.resize(counts[0]+counts[1]+counts[2]);
    };
    loadGeometry();
    Look look;
    int revision=0;
    int presentedRevision=-1;
    auto routed=[&](uint32_t packed){
        auto id=packed>>16;
        if(id>=look.routing.size() || look.routing[id]<0)return packed;
        return (packed&0xffff0000u)|uint32_t(look.routing[id]);
    };
    auto routeEdges=[&](){
        if(!look.routing.empty())for(auto& e:hard){e.info=routed(e.info);e.second=routed(e.second);}
    };
    bool edited=false;
    auto update=[&](){
        auto oldRoutes=look.routing;
        look.sync(sceneDir,revision,base);
        display.setImager(look.imager);
        engine.uploadProjLayers(look.layers.data(),UINT(look.layers.size()));
        engine.uploadUdimTables(look.sets.data(),UINT(look.sets.size()),look.tiles.data(),UINT(look.tiles.size()));
        engine.uploadToonData(look.toon.data(),UINT(look.toon.size()));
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
                hard=objects.fixed;
                objects.lines(hard,inst,0,false);
                routeEdges();display.gpuInk.uploadHard(display.dev.Get(),hard,0);
                if(test)log<<"material patches "<<changes.size()<<" topology "<<rebuild<<" objects "<<objects.edits.size()<<std::endl;
            }
        }
        log<<"look "<<revision<<" mats "<<base.materials.size()<<" tex "<<base.textures.size()<<" lights "<<look.lights.size()<<" toon "<<look.params.toonLightCount<<" sky "<<look.width<<"x"<<look.height<<" intensity "<<look.params.skyIntensity<<std::endl;
        dirty=true;
    };
    update();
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
    // Python may share one vector packet only for static camera/geometry streams.
    if(!std::filesystem::exists(dir/"lineLayout"))
        std::ofstream(dir/"lineLayout")<<sizeof(RtxFrameParams);
    int initialFrame=first;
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
    statusText=L"LIVE";
    while(!quit){
        MSG msg;
        while(PeekMessageW(&msg,nullptr,0,0,PM_REMOVE)){TranslateMessage(&msg);DispatchMessageW(&msg);}
        if(quit||std::filesystem::exists(dir/"stop"))break;
        if(IsIconic(hwnd)){Sleep(10);continue;}
        auto start=Clock::now();
        if(start>=checkSync){
            checkSync=start+std::chrono::milliseconds(lines?12:30);
            int nextScene=0,committed=0;
            if(readState(dir/"sceneVersion")>>nextScene>>committed && nextScene>sceneVersion){
                sceneVersion=nextScene;
                sceneDir=dir/("scene"+std::to_string(sceneVersion));
                if(std::filesystem::exists(sceneDir/"cameras"))loadCameras(sceneDir);
                liveCameras.clear();liveLenses.clear();
                requestedCamera=-2;
                oldCamera=-1;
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
                if(!compareInk&&readState(dir/"lineMode")>>mode&&mode!=autoLineMode){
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
            if(inkState>>version>>channel>>count>>inkVector){
                int shared=0;
                inkState>>shared;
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
                previous=first-1;dirty=true;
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
                        pose=frame;poseMode=true;current=frame;
                        poseUntil=start+std::chrono::milliseconds(450);
                    }
                    if(frame==previous){previous=first-1;dirty=true;}
                }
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
        if((int(vectorLines)!=requestedVector||wanted!=requestedCamera||(lines&&(!running&&requestedFrame!=current||running!=wasRunning)))){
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
        Path layer;
        if(wanted>=0&&inkCamera==selectedCamera&&inkVector==int(vectorLines)&&inkVersion>=0)
            layer=dir/("ink"+std::to_string(inkVersion))/std::to_string(sharedInk?first:current);
        // Draw current-view GPU edges until precise mapped strokes arrive.
        bool waitInk=wanted>=0&&!compareInk&&!layerReady(layer);
        if(waitInk!=lineWaiting){
            lineWaiting=waitInk;dirty=true;
            log<<"line wait "<<lineWaiting<<" frame "<<current<<" shared "<<sharedInk<<std::endl;
        }
        if(start>=repaint){
            displayFps=running?fps:0;
            paintBar(hwnd);repaint=start+std::chrono::milliseconds(50);
        }
        int latest=revision;
        while(std::filesystem::exists(sceneDir/("look"+std::to_string(latest+1)))){
            ++latest;
            if(std::filesystem::exists(sceneDir/("edit"+std::to_string(latest))))break;
        }
        if(latest!=revision){
            revision=latest;edited=false;update();
            if(edited)previous=first-1;
            for(auto i=latest-1;i>=0&&std::filesystem::exists(sceneDir/("look"+std::to_string(i)));--i)
                std::filesystem::remove(sceneDir/("look"+std::to_string(i)));
        }
        if(objects.sample(sceneDir,current,first)){
            if(test)log<<"object sample "<<current<<" revision "<<revision<<std::endl;
            previous=first-1;dirty=true;
        }
        if(dirty){pausedSamples=0;begin=start;rendered=0;}
        if(lineWaiting)layer.clear();
        if(!running&&pausedSamples>=24){Sleep(16);continue;}
        if(current!=previous){
            auto source=framePath(sceneDir,current);
            if(still && !std::filesystem::exists(source))source=framePath(sceneDir,first);
            Stream file(source,true);
            file.vec(cameras);file.vec(verts);file.vec(inst);
            hard.clear();
            if(file.version>=0x52505604)file.vec(hard);
            objects.lines(hard,inst,current-first,true);
            routeEdges();
            display.gpuInk.uploadHard(display.dev.Get(),hard,1);
            const auto& layout=layouts.count(current)?layouts.at(current):layouts.at(first);
            if(verts.size()!=layout.size[0]+layout.size[1]+layout.size[2])throw std::runtime_error("Unexpected frame layout");
            if(layouts.size()>1){
                std::fill(combined.begin(),combined.end(),RtxVertex{});
                for(size_t i=0,a=0,b=0;i<3;a+=layout.size[i],b+=counts[i],++i)
                    std::copy_n(verts.begin()+a,layout.size[i],combined.begin()+b+layout.start[i]);
            }
            auto& stream=layouts.size()>1?combined:verts;
            objects.vertices(base,stream,current-first,inst);
            if(!stream.empty())require(engine.updateDynamicVertices(stream.data(),UINT(stream.size())));
            if(!inst.empty())require(engine.updateInstances(inst));
            previous=current;
        }
        auto cameraSample=[&](auto& table)->const RtxFrameParams&{
            auto& rows=table.at(selectedCamera);
            return rows.at(rows.size()==1?0:current-first);
        };
        cam=liveCameras.count(selectedCamera)?cameraSample(liveCameras):cameras.at(selectedCamera);
        const auto& lens=liveLenses.count(selectedCamera)?cameraSample(liveLenses):cam;
        auto fp=look.params;
        #define CAMERA(field) memcpy(&fp.field,&cam.field,sizeof(fp.field))
        CAMERA(viewProj);CAMERA(invViewProj);CAMERA(viewMatrix);CAMERA(projMatrix);CAMERA(invViewProjRel);
        CAMERA(camPos);CAMERA(camWorldOrigin);CAMERA(camRight);CAMERA(camUp);CAMERA(camFwd);
        // The display pass needs sharp depth and colour, even with lines enabled.
        fp.dofApertureRadius=0;fp.dofFocusDist=0;
        CAMERA(camFovY);CAMERA(camNear);CAMERA(camFar);
        #undef CAMERA
        fp.hasInvViewProjRel=fp.hasViewProjMatrices=true;
        fp.sppThisFrame=1;fp.dlssMode=2;fp.denoiseMode=3;fp.orbitBoostMode=0;
        fp.forceResetAccum=running||dirty;fp.inPlayback=fp.inInteraction=fp.fullPlaybackQuality=running;
        fp.dlssFgMultiplier=1;
        const uint16_t* color=nullptr;const float* depth=nullptr;
        UINT cw=0,ch=0,dw=0,dh=0;
        RtxInteropFrame frame{};
        auto measure=Clock::now();
        Path image,vectorFile;
        bool vectorReady=false;
        if(vectorLines){vectorFile=layer;layer.clear();}
        if(compareInk)vectorFile=dir/("vectors"+std::to_string(current));
            require(engine.renderFrame(fp,look.lights,w,h,0,0,color,cw,ch,depth,dw,dh,nullptr,nullptr,nullptr,&frame));
            if(!frame.valid)throw std::runtime_error("DX12 shared surface unavailable");
            if(test && (current==first||current==180||current==last)){
                auto path=dir/((vectorLines?std::string("vector_"):lines?std::string("lines_"):std::string())+(selectedCamera?"cam"+std::to_string(selectedCamera)+"_":std::string())+std::to_string(revision)+"_fx"+std::to_string(fxVersion)+"_"+std::to_string(current)+".rgba");
                if(!std::filesystem::exists(path))image=path;
            }
            std::copy_n(fx.data()+size_t(current-first)*46,46,display.params);
            if(test&&lines&&exactLines&&!layerReady(layer))image.clear();

            vectorReady=display.gpuInk.loadVectors(display.dev.Get(),vectorFile);
            if(test&&vectorReady&&display.gpuInk.changedBytes)log<<"ink upload "<<display.gpuInk.changedBytes<<" total "<<display.gpuInk.previous.size()<<std::endl;
            if(lines&&vectorLines&&!vectorReady&&!compareInk&&!lineWaiting)dirty=true;
            if(test&&vectorLines&&!vectorReady)image.clear();
            fp.dofApertureRadius=lensEnabled?lens.dofApertureRadius:0;
            fp.dofFocusDist=lens.dofFocusDist;
            fp.dofBlades=lens.dofBlades;fp.dofRotationRad=lens.dofRotationRad;
            fp.dofCurvature=lens.dofCurvature;fp.dofAspectRatio=lens.dofAspectRatio;
            if(test&&!image.empty())log<<"display lens "<<fp.dofFocusDist<<" "<<fp.dofApertureRadius
                <<" depth "<<bool(frame.depth.ntHandle)<<" pre "<<display.beforeFx<<" lines "<<lines<<std::endl;
            display.present(engine,frame,fp,current,layer,image);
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
        if(test&&lines&&!image.empty())log<<"GPU line frame "<<current<<" present_ms "<<std::chrono::duration<double,std::milli>(Clock::now()-measure).count()<<std::endl;
        shown=current;
        auto end=Clock::now();
        if(running){
            if(test && end-start>std::chrono::milliseconds(33))
                log<<"slow frame "<<current<<" ms "<<std::chrono::duration<double,std::milli>(end-start).count()<<" revision "<<revision<<std::endl;
            ++rendered;
            if(current==first){loop=start;if(test)log<<engine.dlssStatusString()<<std::endl;}
            if(test&&current==last)log<<"loop "<<(last-first+1)/std::chrono::duration<double>(end-loop).count()<<" fps revision "<<revision<<std::endl;
            if(end-begin>=std::chrono::seconds(1)){
                fps=rendered/std::chrono::duration<double>(end-begin).count();begin=end;rendered=0;
                if(report++<60)log<<"present "<<fps<<" fps revision "<<revision<<std::endl;
            }
        }else ++pausedSamples;
        std::wostringstream title;
        title<<L"ReaPencil Live   |   "<<current<<L" / "<<last<<L"    "<<std::fixed<<std::setprecision(1)<<fps
             <<L" fps   |   Space "<<(playing?L"Pause":L"Play")<<L"   ·   L Line   ·   C Camera   ·   D/F Step   ·   "<<(limit?L"Scene FPS":L"Uncapped");
        static std::wstring lastTitle;
        if(title.str()!=lastTitle){
            lastTitle=title.str();
            SetWindowTextW(hwnd,lastTitle.c_str());
        }
        dirty=false;
        if(running){
            if(compareInk&&current==last)break;
            current=current==last?first:current+1;
            if(limit>0)std::this_thread::sleep_until(start+std::chrono::duration<double>(1./limit));
        }
    }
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
        bool test=false,acescg=false;
        for(int i=7;i<n;++i){
            if(!wcscmp(args[i],L"compareInk"))compareInk=lines=test=true;
            if(!wcscmp(args[i],L"test"))test=true;
            if(!wcscmp(args[i],L"acescg"))acescg=true;
        }
        LocalFree(args);
        run(app,dir,w,h,test,acescg,log);
        return 0;
    }catch(const std::exception& e){log<<"ERROR "<<e.what()<<std::endl;return 1;}
}
