// RTX / Maya adapter. LiveInk owns the same DXR passes as ReaPencilViewer.
// GL only composites the premultiplied, cached RGBA8 texture into VP2.
struct MayaInkPass : MUserRenderOperation {
    MayaInkPass():MUserRenderOperation("ReaPencil_DXR_ink"){}
    live::LiveInk ink;
    live::ComPtr<ID3D12CommandAllocator> alloc;
    live::ComPtr<ID3D12GraphicsCommandList> cmd;
    live::ComPtr<ID3D12Resource> surface;
    GLuint tex=0,prog=0;
    std::string panel,error,table;
    std::vector<char> packet;
    bool tableDirty=false,exact=false;
    uint64_t screens=0;
    live::Path shader,capture;
    UINT w=0,h=0;
    uint64_t serial=0,uploaded=0,drawn=0,dispatches=0,presents=0;
    float origin[3]={},matrix[16]={},initial[16]={};
    bool failed=false,pointsChanged=false;
    reatoon_rtx::RtxFrameParams camera{};
    // A visibility-clipped stroke packet is valid only for the view that built it.
    double sourceView[32]{};
    bool hasView=false, matched=false, worldPacket=false;
    // The CPU layer belongs to a particular panel, camera and time. This
    // identity is independent of DXR history (including in orthographic VP2).
    std::string setupPanel,sourceCamera;
    double sourceFrame=0;
    bool allowPrecise=false,precise=false;
    UINT texW=0,texH=0;
    bool matchesView() const {
        if(!precise && (!hasView || isPlaybackActive() || worldPacket)) return true;
        M3dView view;
        if(!M3dView::getM3dViewFromModelPanel(MString(panel.c_str()),view)
           || view.portWidth()!=w || view.portHeight()!=h) return false;
        if(precise){
            if(isPlaybackActive() || std::fabs(MAnimControl::currentTime().as(MTime::uiUnit())-sourceFrame)>1e-6)
                return false;
            MDagPath cam;
            if(!view.getCamera(cam)||sourceCamera!=cam.fullPathName().asUTF8())return false;
            auto world=cam.inclusiveMatrix();
            for(int i=0;i<16;++i)
                if(std::fabs(sourceView[i]-world(i/4,i%4))>1e-7)return false;
        }else{
            if(!gRtxSetupCamWorldValid) return false;
            for(int i=0;i<16;++i)
                if(std::fabs(sourceView[i]-gRtxSetupCamWorld[i])>1e-7) return false;
        }
        MMatrix projection;
        if(!view.projectionMatrix(projection)) return false;
        for(int i=0;i<16;++i)
            if(i!=10 && i!=14 && std::fabs(sourceView[i+16]-projection(i/4,i%4))>1e-6) return false;
        return true;
    }
    bool active()const{
        return matched&&!failed&&w&&h&&(precise ? (allowPrecise&&panel==setupPanel)
            : (gRtxActiveThisFrame&&!gRtxCamIsOrtho&&panel==gTemporalPanel));
    }
    void release(){
        if(tex)glDeleteTextures(1,&tex);
        tex=0;texW=texH=0;
        surface.Reset();cmd.Reset();alloc.Reset();
        ink=live::LiveInk{};uploaded=drawn=0;
    }
    void init(ID3D12Device* dev){
        release();
        ink.init(dev,w,h,shader);
        ink.cacheEnabled=false;
        tableDirty=!table.empty();
        live::check(dev->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT,IID_PPV_ARGS(&alloc)));
        live::check(dev->CreateCommandList(0,D3D12_COMMAND_LIST_TYPE_DIRECT,alloc.Get(),nullptr,IID_PPV_ARGS(&cmd)));
        live::check(cmd->Close());
        D3D12_HEAP_PROPERTIES hp={D3D12_HEAP_TYPE_READBACK};
        D3D12_RESOURCE_DESC rd={D3D12_RESOURCE_DIMENSION_BUFFER,0,UINT64(w)*h*4,1,1,1,DXGI_FORMAT_UNKNOWN,{1,0},D3D12_TEXTURE_LAYOUT_ROW_MAJOR};
        live::check(dev->CreateCommittedResource(&hp,D3D12_HEAP_FLAG_NONE,&rd,D3D12_RESOURCE_STATE_COPY_DEST,nullptr,IID_PPV_ARGS(&surface)));
        allocateTexture();
    }
    void allocateTexture(){
        GLint old=0;
        glGetIntegerv(GL_TEXTURE_BINDING_2D,&old);
        if(!tex)glGenTextures(1,&tex);
        glBindTexture(GL_TEXTURE_2D,tex);
        glTexParameteri(GL_TEXTURE_2D,GL_TEXTURE_MIN_FILTER,GL_NEAREST);
        glTexParameteri(GL_TEXTURE_2D,GL_TEXTURE_MAG_FILTER,GL_NEAREST);
        GLint unpack;
        glGetIntegerv(0x88EF,&unpack);
        gGl.bindBuffer(0x88EC,0);
        glTexImage2D(GL_TEXTURE_2D,0,GL_RGBA8,w,h,0,GL_RGBA,GL_UNSIGNED_BYTE,nullptr);
        texW=w;texH=h;
        gGl.bindBuffer(0x88EC,unpack);
        glBindTexture(GL_TEXTURE_2D,old);
    }
    void render(){
        // A settled CPU packet is already rasterized. It requires neither a
        // ray-tracing device nor a DX12 heap, and is never a motion fallback.
        if(precise){
            if(drawn==serial && tex && texW==w && texH==h)return;
            if(packet.size()!=size_t(w)*h*4)throw std::runtime_error("Invalid CPU line layer");
            if(surface)release();
            if(!tex||texW!=w||texH!=h)allocateTexture();
            upload(packet.data());
            drawn=serial;pointsChanged=false;
            return;
        }
        auto queue=static_cast<ID3D12CommandQueue*>(gRtxEngine.viewerQueue());
        if(!queue)return;
        live::ComPtr<ID3D12Device> dev;
        live::check(queue->GetDevice(IID_PPV_ARGS(&dev)));
        if(!surface||ink.width!=w||ink.height!=h)init(dev.Get());
        if(tableDirty){
            std::istringstream input(table,std::ios::binary);
            if(!ink.loadStyles(input))throw std::runtime_error("Invalid line style table");
            tableDirty=false;
        }
        if(uploaded!=serial){
            ink.screenOnly=false;
            if(!exact){
                std::istringstream unused;
                if(!ink.uploadVectors(dev.Get(),unused,packet.size(),L"@maya",&packet))
                    throw std::runtime_error("Invalid DXR line data");
            }
            uploaded=serial;
            memcpy(initial,camera.viewProj,sizeof(initial));
            memcpy(ink.sourceEye,origin,sizeof(origin));
        }
        // During actual deformation never project an old world-space packet
        // over new triangles. The live screen pass uses the current TLAS.
        if(drawn==serial&&gRtxDeformedThisFrame&&!table.empty()&&(!worldPacket||isPlaybackActive()))ink.screenOnly=true;
        if(pointsChanged)ink.screenOnly=false;
        if(!pointsChanged&&drawn==serial&&!gRtxDeformedThisFrame&&!memcmp(matrix,camera.viewProj,sizeof(matrix)))return;
        ink.sourceEye[3]=memcmp(initial,camera.viewProj,sizeof(initial))?1.f:0.f;
        if(exact&&!ink.screenOnly){
            if(packet.size()!=size_t(w)*h*4)throw std::runtime_error("Invalid exact line layer");
            upload(packet.data());
        }else{
        live::check(alloc->Reset());live::check(cmd->Reset(alloc.Get(),nullptr));
        if(!ink.draw(cmd.Get(),gRtxEngine,camera)){live::check(cmd->Close());return;}
        D3D12_RESOURCE_BARRIER b{};
        b.Transition={ink.rgba.Get(),0,D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE,D3D12_RESOURCE_STATE_COPY_SOURCE};
        cmd->ResourceBarrier(1,&b);
        cmd->CopyBufferRegion(surface.Get(),0,ink.rgba.Get(),0,UINT64(w)*h*4);
        std::swap(b.Transition.StateBefore,b.Transition.StateAfter);
        cmd->ResourceBarrier(1,&b);
        live::check(cmd->Close());
        ID3D12CommandList* lists[]={cmd.Get()};
        queue->ExecuteCommandLists(1,lists);
        gRtxEngine.waitInteropDx12Done();
        void* pixels=nullptr;
        live::check(surface->Map(0,nullptr,&pixels));
        upload(pixels);
        surface->Unmap(0,nullptr);
        ++dispatches;
        if(ink.screenOnly)++screens;
        }
        memcpy(matrix,camera.viewProj,sizeof(matrix));
        drawn=serial;pointsChanged=false;
    }
    void upload(const void* pixels){
        GLint prev,alignment,rowLength,unpack,skipPixels,skipRows;
        glGetIntegerv(0x88EF,&unpack);
        gGl.bindBuffer(0x88EC,0);
        glGetIntegerv(GL_TEXTURE_BINDING_2D,&prev);glBindTexture(GL_TEXTURE_2D,tex);
        glGetIntegerv(GL_UNPACK_ALIGNMENT,&alignment);glGetIntegerv(GL_UNPACK_ROW_LENGTH,&rowLength);
        glGetIntegerv(GL_UNPACK_SKIP_PIXELS,&skipPixels);glGetIntegerv(GL_UNPACK_SKIP_ROWS,&skipRows);
        glPixelStorei(GL_UNPACK_SKIP_PIXELS,0);glPixelStorei(GL_UNPACK_SKIP_ROWS,0);
        glPixelStorei(GL_UNPACK_ALIGNMENT,1);glPixelStorei(GL_UNPACK_ROW_LENGTH,0);
        glTexSubImage2D(GL_TEXTURE_2D,0,0,0,w,h,GL_RGBA,GL_UNSIGNED_BYTE,pixels);
        gGl.bindBuffer(0x88EC,unpack);
        glPixelStorei(GL_UNPACK_ALIGNMENT,alignment);glPixelStorei(GL_UNPACK_ROW_LENGTH,rowLength);
        glPixelStorei(GL_UNPACK_SKIP_PIXELS,skipPixels);glPixelStorei(GL_UNPACK_SKIP_ROWS,skipRows);
        glBindTexture(GL_TEXTURE_2D,prev);

    }
    void composite(){
        if(!prog){
            auto compile=[](GLenum type,const char* text){
                GLuint sh=gGl.createShader(type);
                gGl.shaderSource(sh,1,&text,nullptr);gGl.compileShader(sh);return sh;
            };
            GLuint vs=compile(GL_VERTEX_SHADER,"#version 330 core\nout vec2 uv;void main(){vec2 p=vec2(gl_VertexID==1?2.:0.,gl_VertexID==2?2.:0.);uv=vec2(p.x,1.-p.y);gl_Position=vec4(p*2.-1.,0.,1.);}");
            GLuint fs=compile(GL_FRAGMENT_SHADER,"#version 330 core\nin vec2 uv;uniform sampler2D ink;out vec4 color;void main(){color=texture(ink,uv);}");
            prog=gGl.createProgram();gGl.attachShader(prog,vs);gGl.attachShader(prog,fs);gGl.linkProgram(prog);
            gGl.deleteShader(vs);gGl.deleteShader(fs);
            GLint ok=0;gGl.getProgramiv(prog,GL_LINK_STATUS,&ok);
            if(!ok)throw std::runtime_error("Line compositing failed");
        }
        GLint program,vao,unit,prev,s,d,sa,da;
        glGetIntegerv(GL_CURRENT_PROGRAM,&program);glGetIntegerv(GL_VERTEX_ARRAY_BINDING,&vao);
        glGetIntegerv(GL_ACTIVE_TEXTURE,&unit);gGl.activeTexture(GL_TEXTURE0);
        glGetIntegerv(GL_TEXTURE_BINDING_2D,&prev);
        glGetIntegerv(GL_BLEND_SRC_RGB,&s);glGetIntegerv(GL_BLEND_DST_RGB,&d);
        glGetIntegerv(GL_BLEND_SRC_ALPHA,&sa);glGetIntegerv(GL_BLEND_DST_ALPHA,&da);
        bool blend=glIsEnabled(GL_BLEND),depth=glIsEnabled(GL_DEPTH_TEST),cull=glIsEnabled(GL_CULL_FACE);
        glDisable(GL_CULL_FACE);glDisable(GL_DEPTH_TEST);glEnable(GL_BLEND);
        bool srgb=glIsEnabled(GL_FRAMEBUFFER_SRGB);
        if(srgb)glDisable(GL_FRAMEBUFFER_SRGB);
        glBlendFunc(GL_ONE,GL_ONE_MINUS_SRC_ALPHA);
        gGl.useProgram(prog);gGl.bindVertexArray(gRtxGlVao);glBindTexture(GL_TEXTURE_2D,tex);
        if(!capture.empty()){
            void* pixels=nullptr;
            if(precise){
                // Opt-in diagnostic readback. Read the bound GL texture,
                // not the source packet, so upload errors are measurable.
                std::vector<char> rgba(size_t(w)*h*4);
                GLint pack,alignment,rowLength,skipPixels,skipRows;
                glGetIntegerv(0x88ED,&pack);
                glGetIntegerv(GL_PACK_ALIGNMENT,&alignment);glGetIntegerv(GL_PACK_ROW_LENGTH,&rowLength);
                glGetIntegerv(GL_PACK_SKIP_PIXELS,&skipPixels);glGetIntegerv(GL_PACK_SKIP_ROWS,&skipRows);
                gGl.bindBuffer(0x88EB,0);
                glPixelStorei(GL_PACK_ALIGNMENT,1);glPixelStorei(GL_PACK_ROW_LENGTH,0);
                glPixelStorei(GL_PACK_SKIP_PIXELS,0);glPixelStorei(GL_PACK_SKIP_ROWS,0);
                glGetTexImage(GL_TEXTURE_2D,0,GL_RGBA,GL_UNSIGNED_BYTE,rgba.data());
                glPixelStorei(GL_PACK_ALIGNMENT,alignment);glPixelStorei(GL_PACK_ROW_LENGTH,rowLength);
                glPixelStorei(GL_PACK_SKIP_PIXELS,skipPixels);glPixelStorei(GL_PACK_SKIP_ROWS,skipRows);
                gGl.bindBuffer(0x88EB,pack);
                std::ofstream(capture,std::ios::binary).write(rgba.data(),rgba.size());
            }else if(exact&&!ink.screenOnly){
                std::ofstream(capture,std::ios::binary).write(packet.data(),packet.size());
            }else if(SUCCEEDED(surface->Map(0,nullptr,&pixels))){
                std::ofstream(capture,std::ios::binary).write((const char*)pixels,size_t(w)*h*4);
                surface->Unmap(0,nullptr);
            }
            capture.clear();
        }
        glDrawArrays(GL_TRIANGLES,0,3);
        glBindTexture(GL_TEXTURE_2D,prev);gGl.activeTexture(unit);
        gGl.useProgram(program);gGl.bindVertexArray(vao);
        gGl.blendFuncSeparate(s,d,sa,da);
        if(srgb)glEnable(GL_FRAMEBUFFER_SRGB);
        if(!blend)glDisable(GL_BLEND);
        if(depth)glEnable(GL_DEPTH_TEST);
        if(cull)glEnable(GL_CULL_FACE);
        ++presents;
    }
    void drawLayer(){
        try{
            if(!ensureRtxGlPipeline())throw std::runtime_error("Line OpenGL pipeline unavailable");
            render();if(drawn==serial)composite();
        }catch(const std::exception& ex){failed=true;error=ex.what();gLastError=error;}
    }
    MStatus execute(const MDrawContext&) override{
        drawLayer();
        return MS::kSuccess;
    }
};
static MayaInkPass& mayaInk(){static MayaInkPass pass;return pass;}
// The DXR draw finishes its fence before returning to Maya. Only the
// edited point range is staged, never the complete line/texture packet.
extern "C" __declspec(dllexport) int rp_ink_points(UINT first,const void* src,UINT bytes){
    auto& p=mayaInk();
    auto& gpu=p.ink;
    if(!p.worldPacket||p.uploaded!=p.serial||!src||!bytes||!gpu.vectors||
       uint64_t(first)+bytes>gpu.vectors->GetDesc().Width)return 0;
    void* mapped=nullptr;
    D3D12_RANGE empty{0,0};
    if(FAILED(gpu.vectors->Map(0,&empty,&mapped)))return 0;
    memcpy(static_cast<char*>(mapped)+first,src,bytes);
    D3D12_RANGE range{first,SIZE_T(first)+bytes};
    gpu.vectors->Unmap(0,&range);
    if(gpu.resident){
        if(gpu.previous.size()>=range.End)memcpy(gpu.previous.data()+first,src,bytes);
        auto key=std::make_pair(first,bytes);
        if(std::find(gpu.copies.begin(),gpu.copies.end(),key)==gpu.copies.end())gpu.copies.push_back(key);
    }
    p.pointsChanged=true;
    return 1;
}
extern "C" __declspec(dllexport) void rp_ink_view(const double* values){
    auto& p=mayaInk();
    memcpy(p.sourceView,values,sizeof(p.sourceView));
    p.hasView=true;p.precise=false;
}
extern "C" __declspec(dllexport) void rp_ink_exact_view(const char* camera,double frame,const double* values){
    rp_ink_view(values);
    auto& p=mayaInk();
    p.sourceCamera=camera;p.sourceFrame=frame;p.precise=true;
}
extern "C" __declspec(dllexport) int rp_ink_bound(){return mayaInk().active()?1:0;}
extern "C" __declspec(dllexport) void rp_ink_packet(const char* panel,const wchar_t* shader,const char* data,size_t bytes,UINT w,UINT h,const float* eye){
    auto& p=mayaInk();
    if(!panel){p.precise=p.hasView=p.matched=false;p.w=p.h=0;p.packet.clear();p.failed=false;p.error.clear();p.capture.clear();return;}
    p.exact=(eye==nullptr);p.panel=panel;p.shader=shader;p.w=w;p.h=h;p.packet.assign(data,data+bytes);
    // uploadVectors swaps the staging vector, so retain the format separately.
    p.worldPacket=eye && bytes>=16 && !memcmp(data,"2VRB",4);
    if(eye)memcpy(p.origin,eye,sizeof(p.origin));
    ++p.serial;
}
extern "C" __declspec(dllexport) const char* rp_ink_stats(){
    auto& p=mayaInk();static std::string text;
    text=std::to_string(p.serial)+" "+std::to_string(p.drawn)+" "+std::to_string(p.dispatches)+" "+std::to_string(p.presents)+" "+std::to_string(p.ink.changedBytes)+" "+p.error;
    return text.c_str();
}

extern "C" __declspec(dllexport) void rp_ink_capture(const wchar_t* path){mayaInk().capture=path;}

#ifdef REAPENCIL_TEST_GL
// Test build only. The isolated mayapy process owns a current OpenGL context
// and a bound RGBA8 framebuffer. Exercise the same path as the VP2 operation.
extern "C" __declspec(dllexport) int rp_ink_test_draw(){
    auto& pass=mayaInk();
    if(!pass.precise||!pass.w||!pass.h||!wglGetCurrentContext())return 0;
    auto previous=pass.presents;
    pass.drawLayer();
    return !pass.failed&&pass.presents>previous;
}
#endif


extern "C" __declspec(dllexport) const char* rp_ink_objects(){
    static std::string names;
    names.clear();
    for(size_t i=1;i<gRtxLightLinkObjPaths.size();++i){
        const auto& path=gRtxLightLinkObjPaths[i];
        if(path.isValid())names+=std::to_string(i)+" "+path.fullPathName().asUTF8()+"\n";
    }
    return names.c_str();
}
extern "C" __declspec(dllexport) void rp_ink_styles(const char* bytes,size_t n){
    auto& p=mayaInk();p.table.assign(bytes,n);p.tableDirty=true;
}
extern "C" __declspec(dllexport) unsigned long long rp_ink_screen_frames(){return mayaInk().screens;}
