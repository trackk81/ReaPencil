static void captureViewerOsl(){
    auto& osl=gViewerLook.osl;
    if(gOslBindings.empty()){
        osl={};
        return;
    }
    osl.instructions=gOslInstrs;
    osl.constants=gOslConsts4;
    osl.params=gOslParams4;
    osl.probes=gOslProbes;
    osl.stages=gOslStages;
    osl.bindings=gOslBindings;
    // The viewport can reorder its object table after Live opens.
    collectOslTransforms(viewerObjectPaths,osl.inv,osl.world);
}

static void viewerImager(){
    auto& i=gViewerLook.imager;
    i.enabled=gRtxImagerEnabled?1.f:0.f;
    i.exposure=gRtxImagerExposureMul;i.saturation=gRtxImagerSat;
    i.contrast=gRtxImagerContrast;i.pivot=gRtxImagerPivot;
    std::memcpy(i.lut,gRtxImagerLut,sizeof(i.lut));
}

static void saveViewerLook(reatoon_rtx::RtxSceneUpload& upload,int revision) {
    viewerImager();
    auto& fp=gViewerLook.params;
    fp={};
    for(int i=0;i<16;++i) fp.skyInvRot[i]=float(gSkyInvRot(i/4,i%4));
            fp.skyColorTint[0] = gSkyColorTint[0];
            fp.skyColorTint[1] = gSkyColorTint[1];
            fp.skyColorTint[2] = gSkyColorTint[2];
            fp.skyIntensity = gSkyDomeActive ? gSkyParams[2] : 0.0f;
            fp.skyDiffScale = gSkyParams[0];
            fp.skySpecScale = gSkyParams[1];
            fp.skyCameraVis = gSkyCameraVis | (gSkyCastShadows ? 2u : 0u);
            fp.onlyArnoldPrimary = (gRtxOnlyArnoldPrimary && !gRtxHandlesAiToon) ? 1u : 0u;
            // Populate unified DX12 aiToon / Lambert / surfaceShader directional light params
            fp.toonLightCount = static_cast<uint32_t>(std::clamp(gLightCount, 0, 4));
            fp.toonEnergyConserving = 1u;
            fp.toonCastShadows = (gShadowsEnabled && gLightCount > 0 && gLights[0].castShadows && gLights[0].shadowDensity > 0.0f) ? 1u : 0u;
            fp.toonShadowDensity = (gLightCount > 0) ? gLights[0].shadowDensity : 1.0f;
            for (uint32_t li = 0u; li < fp.toonLightCount; ++li) {
                std::memcpy(fp.toonLightDirFlags[li], gLights[li].dirFlags, sizeof(float) * 4u);
                std::memcpy(fp.toonLightColorLum[li], gLights[li].colorLum, sizeof(float) * 4u);
            }
            fp.volFogMode = gVolFogResolved.mode;
            fp.volFogDensity = gVolFogResolved.density;
            fp.volFogAniso = gVolFogResolved.aniso;
            fp.volFogAtten = gVolFogResolved.atten;
            fp.volFogColor[0] = gVolFogResolved.color[0];
            fp.volFogColor[1] = gVolFogResolved.color[1];
            fp.volFogColor[2] = gVolFogResolved.color[2];
            fp.volFogMaxDist = gVolFogResolved.maxDist;
            fp.volFogAttenColor[0] = gVolFogResolved.attenColor[0];
            fp.volFogAttenColor[1] = gVolFogResolved.attenColor[1];
            fp.volFogAttenColor[2] = gVolFogResolved.attenColor[2];
            fp.volFogHeight = gVolFogResolved.height;
            fp.volFogGroundPt[0] = gVolFogResolved.groundPt[0];
            fp.volFogGroundPt[1] = gVolFogResolved.groundPt[1];
            fp.volFogGroundPt[2] = gVolFogResolved.groundPt[2];
            fp.volFogAffectCam = gVolFogResolved.affectCam;
            fp.volFogGroundN[0] = gVolFogResolved.groundN[0];
            fp.volFogGroundN[1] = gVolFogResolved.groundN[1];
            fp.volFogGroundN[2] = gVolFogResolved.groundN[2];
            fp.volFogSamples = gVolFogResolved.samples;
            fp.skyVolumeScale = gSkyVolumeScale;
            updateRtxLightLinkMasks();
            fp.lightLinkObjCount = gRtxLightLinkActiveObjCount;
            fp.lightBlockerCount = static_cast<uint32_t>(std::min<size_t>(gRtxLightBlockers.size(), 64u));

    readLiveRenderDepth(fp);
    fp.onlyArnoldPrimary=0;
    gViewerLook.toon=gRtxActiveToonData;
    gViewerLook.lights=resolvedRtxLights();
    gViewerLook.mesh=gRtxMeshLightTris;
    gViewerLook.blockers=gRtxLightBlockers;
    gViewerLook.masks=gRtxLightLinkMasks;
    captureViewerOsl();
    gViewerLook.sync(gViewerDir,revision,upload,gRtxSkyW,gRtxSkyH,&gRtxSkyRgba);
    // Only the first complete capture owns these files. Never replace a
    // later material edit or keep an upload pointer into a released vector.
    if(revision==0){
        for(size_t i=0;i<std::min(gTextures.size(),upload.textures.size());++i){
            auto& slot=gTextures[i];
            auto& tex=upload.textures[i];
            if(slot.rtxRgba16f.empty()||tex.rgba16f!=slot.rtxRgba16f.data()||
               slot.rtxRgba16f.size()!=size_t(tex.width)*tex.height*4u)continue;
            auto view=live::mapHalfTexture(gViewerDir,i,tex);
            if(!view)continue;
            slot.capturedHalf=std::move(view);
            tex.rgba16f=slot.halfPixels();
            std::vector<uint16_t>().swap(slot.rtxRgba16f);
        }
    }
}

static reatoon_rtx::RtxFrameParams viewerCamera(const char* camera,double aspect) {
    MSelectionList list;
    MDagPath path;
    if(!list.add(camera)||!list.getDagPath(0,path))throw std::runtime_error("Camera not found");
    if(!path.hasFn(MFn::kCamera))path.extendToShape();
    MStatus status;
    MFnCamera fn(path,&status);
    if(!status||fn.isOrtho())throw std::runtime_error("Select a perspective camera");
    double l,r,b,t,n=fn.nearClippingPlane(),f=fn.farClippingPlane();
    fn.getRenderingFrustum(aspect,l,r,b,t);
    MMatrix viewMtx=path.inclusiveMatrixInverse(),projMtx;
    projMtx.setToIdentity();
    projMtx(0,0)=2*n/(r-l);projMtx(1,1)=2*n/(t-b);
    projMtx(2,0)=(r+l)/(r-l);projMtx(2,1)=(t+b)/(t-b);
    projMtx(2,2)=-(f+n)/(f-n);projMtx(2,3)=-1;
    projMtx(3,2)=-2*f*n/(f-n);projMtx(3,3)=0;
    MMatrix viewProj=viewMtx*projMtx,invViewProj=viewProj.inverse();
    reatoon_rtx::RtxFrameParams fp{};
            for (int r = 0; r < 4; ++r) {
                for (int c = 0; c < 4; ++c) {
                    fp.viewProj[r * 4 + c] = static_cast<float>(viewProj(r, c));
                    fp.invViewProj[r * 4 + c] = static_cast<float>(invViewProj(r, c));
                    fp.skyInvRot[r * 4 + c] = static_cast<float>(gSkyInvRot(r, c));
                }
            }
             {
                // Camera-relative inverse projection (inv(projMtx) * camRotScale) computed in FP64:
                // Eliminates catastrophic FP32 cancellation in mul(gInvViewProj, (ndc, -1, 1)) when
                // Maya's default persp nearClipPlane=0.1 amplifies large world camPos by 1/near = 10x!
                MMatrix camWorldMtx = viewMtx.inverse();
                MMatrix camRotScale = camWorldMtx;
                camRotScale(3, 0) = 0.0;
                camRotScale(3, 1) = 0.0;
                camRotScale(3, 2) = 0.0;
                camRotScale(3, 3) = 1.0;
                MMatrix invVpRel = projMtx.inverse() * camRotScale;
                for (int r = 0; r < 4; ++r) {
                    for (int c = 0; c < 4; ++c) {
                        fp.viewMatrix[r * 4 + c] = static_cast<float>(viewMtx(r, c));
                        fp.invViewProjRel[r * 4 + c] = static_cast<float>(invVpRel(r, c));
                    }
                    // Match bottom-up OpenGL texture coordinates & Reversed-Z [1=near, 0=far] D3D12 depth in rtx_pathtracer.hlsl
                    // Computed in FP64 so far=1e6..1e9 never suffers FP32/FP16 depth collapse on Maya's default persp (near=0.1)!
                    fp.projMatrix[r * 4 + 0] = static_cast<float>(projMtx(r, 0));
                    fp.projMatrix[r * 4 + 1] = static_cast<float>(-projMtx(r, 1));
                    fp.projMatrix[r * 4 + 2] = static_cast<float>(0.5 * projMtx(r, 3) - 0.5 * projMtx(r, 2));
                    fp.projMatrix[r * 4 + 3] = static_cast<float>(projMtx(r, 3));
                }
                fp.camWorldOrigin[0] = static_cast<float>(camWorldMtx(3, 0));
                fp.camWorldOrigin[1] = static_cast<float>(camWorldMtx(3, 1));
                fp.camWorldOrigin[2] = static_cast<float>(camWorldMtx(3, 2));
                fp.hasInvViewProjRel = true;
                fp.hasViewProjMatrices = true;
            }

    const MMatrix w=path.inclusiveMatrix();
    for(int i=0;i<3;++i){
        fp.camPos[i]=fp.camWorldOrigin[i];fp.camRight[i]=float(w(0,i));
        fp.camUp[i]=float(w(1,i));fp.camFwd[i]=-float(w(2,i));
    }
    fp.camNear=float(n);fp.camFar=float(f);fp.camFovY=float(2*atan((t-b)/(2*n)));
    CameraDofState lens{};
    { // Send the lens independently of the live master toggle.
        const double camWorldScale = std::sqrt(
            w(2, 0) * w(2, 0) +
            w(2, 1) * w(2, 1) +
            w(2, 2) * w(2, 2)
        );
        const float ws = (camWorldScale > 1e-6) ? static_cast<float>(camWorldScale) : 1.0f;

        bool aiDofOn = false;
        float aiFocus = 5.0f;
        float aiAperSize = 0.0f;
        int aiBlades = 0;
        float aiRotDeg = 0.0f;
        float aiCurv = 0.0f;
        float aiAspect = 1.0f;
        {
            MStatus dnSt;
            MFnDependencyNode fnCamNode(path.node(), &dnSt);
            if (dnSt) {
                MStatus pSt;
                MPlug pEn = fnCamNode.findPlug("aiEnableDOF", true, &pSt);
                if (pSt) aiDofOn = pEn.asBool();
                MPlug pFd = fnCamNode.findPlug("aiFocusDistance", true, &pSt);
                if (pSt) aiFocus = static_cast<float>(pFd.asDouble());
                MPlug pAs = fnCamNode.findPlug("aiApertureSize", true, &pSt);
                if (pSt) aiAperSize = static_cast<float>(pAs.asDouble());
                MPlug pBl = fnCamNode.findPlug("aiApertureBlades", true, &pSt);
                if (pSt) aiBlades = pBl.asInt();
                MPlug pRt = fnCamNode.findPlug("aiApertureRotation", true, &pSt);
                if (pSt) aiRotDeg = static_cast<float>(pRt.asDouble());
                MPlug pCv = fnCamNode.findPlug("aiApertureBladeCurvature", true, &pSt);
                if (pSt) aiCurv = static_cast<float>(pCv.asDouble());
                MPlug pAr = fnCamNode.findPlug("aiApertureAspectRatio", true, &pSt);
                if (pSt) aiAspect = static_cast<float>(pAr.asDouble());
            }
        }

        if (aiDofOn && aiAperSize > 1e-5f) {
            lens.enabled = true;
            lens.focusDist = std::max(aiFocus * ws, fp.camNear * 1.05f);
            lens.apertureRadius = aiAperSize * ws;
        } else {
            MStatus dSt;
            bool mayaDofOn = fn.isDepthOfField(&dSt) && dSt;
            if (mayaDofOn) {
                double fd = fn.focusDistance(&dSt);
                double fstop = fn.fStop(&dSt);
                double flMm = fn.focalLength(&dSt);
                double camSc = fn.cameraScale(&dSt);
                double frScale = 1.0;
                {
                    MStatus dnSt2, pSt2;
                    MFnDependencyNode fnCamNode2(path.node(), &dnSt2);
                    if (dnSt2) {
                        MPlug pFrs = fnCamNode2.findPlug("focusRegionScale", true, &pSt2);
                        if (pSt2) frScale = pFrs.asDouble();
                    }
                }
                // Maya focalLength is in mm -> internal cm = flMm * 0.1; entrance pupil radius = 0.5 * f / fStop
                double flCm = std::max(flMm, 0.1) * 0.1 * std::max(camSc, 1e-4);
                double aperR = (0.5 * flCm) / (std::max(fstop, 0.05) * std::max(frScale, 1e-4));
                if (aperR > 1e-5 && fd > 1e-4) {
                    lens.enabled = true;
                    lens.focusDist = std::max(static_cast<float>(fd) * ws, fp.camNear * 1.05f);
                    lens.apertureRadius = static_cast<float>(aperR) * ws;
                }
            }
        }
        if (lens.enabled) {
            lens.blades = static_cast<uint32_t>(std::clamp(aiBlades, 0, 40));
            lens.rotationRad = aiRotDeg * (3.14159265359f / 180.0f);
            lens.curvature = std::clamp(aiCurv, -20.0f, 20.0f);
            lens.aspectRatio = std::clamp(aiAspect, 0.1f, 10.0f);
        }
    }
    if(lens.enabled){
        fp.dofFocusDist=lens.focusDist;
        fp.dofApertureRadius=lens.apertureRadius;
        fp.dofBlades=lens.blades;fp.dofRotationRad=lens.rotationRad;
        fp.dofCurvature=lens.curvature;fp.dofAspectRatio=lens.aspectRatio;
    }
    return fp;
}

// Keep the viewer stream independent of later edits/rebuilds in Maya Preview.
// Evaluate hard edges at the Pencil render level independently of the RTX display stream.
struct CageEdges {
    MDagPath path;
    struct Pair {int a,b;uint32_t info,second;};
    std::vector<Pair> pairs;
    int points=0,level=0;
    MObject evaluate(MObject& owner) const {
        MFnMesh mesh(path);
        if(!level)return mesh.object();
        MMeshSmoothOptions options;
        if(!mesh.getSmoothMeshDisplayOptions(options))return MObject::kNullObj;
        options.setDivisions(level);
        options.setSmoothUVs(false);
        MStatus st;
        MFnMeshData data;
        owner=data.create(&st);
        if(!st)return MObject::kNullObj;
        MObject evaluated=mesh.generateSmoothMesh(owner,&options,&st);
        return st?evaluated:MObject::kNullObj;
    }
    void append(std::vector<live::HardEdge>& dst,MFnMesh* prepared=nullptr,bool local=false) const {
        MStatus st;
        if(!path.isValid()||(!local&&!path.isVisible()))return;
        MObject owner;
        MPointArray positions;
        if(prepared){
            if(!prepared->getPoints(positions,MSpace::kObject))return;
        }else{
            MObject obj=evaluate(owner);
            if(obj.isNull())return;
            MFnMesh mesh(obj,&st);
            if(!st||!mesh.getPoints(positions,MSpace::kObject))return;
        }
        if(int(positions.length())!=points)return;
        MMatrix world=local?MMatrix::identity:path.inclusiveMatrix();
        auto transform=[&](int id,float* xyz){
            MPoint v=positions[id]*world;
            xyz[0]=float(v.x);xyz[1]=float(v.y);xyz[2]=float(v.z);
        };
        for(const auto& pair:pairs){
            live::HardEdge line;
            transform(pair.a,line.a);transform(pair.b,line.b);
            line.info=pair.info;line.second=pair.second;
            dst.push_back(line);
        }
    }
};
static std::vector<CageEdges> animatedCages;
static void captureCages(uint32_t only=0, MeshMaterialLookup* replacement=nullptr,
        std::vector<live::HardEdge>* patch=nullptr, bool local=false){
    if(!only)animatedCages.clear();
    const bool smooth=std::filesystem::exists(gViewerDir/"lineSmooth");
    std::vector<live::HardEdge> fixed;
    for(uint32_t id=only?only:1;id<(only?only+1:gRtxLightLinkObjPaths.size());++id){
        auto path=replacement?replacement->dagPath:gRtxLightLinkObjPaths[id];
        auto key=dagPathKey(path);
        auto it=gActiveMeshMap.find(key);
        if(!replacement && it==gActiveMeshMap.end())continue;
        auto& entry=replacement?*replacement:it->second;
        MStatus st;
        MFnMesh source(path,&st);
        if(!st)continue;
        CageEdges cage;
        cage.path=path;
        MObject owner;
        if(smooth){
            MFnDependencyNode dep(path.node());
            if(dep.findPlug("displaySmoothMesh",false).asInt()!=0){
                auto attr=dep.findPlug("useSmoothPreviewForRender",false).asBool()?"smoothLevel":"renderSmoothLevel";
                cage.level=std::clamp(dep.findPlug(attr,false).asInt(),0,8);
                uint64_t faces=source.numFaceVertices();
                for(int l=1;l<cage.level;l++)faces*=4;
                if(faces>2000000)cage.level=0;

            }
        }
        MObject evaluated=cage.evaluate(owner);
        if(evaluated.isNull())continue;
        MFnMesh mesh(evaluated,&st);
        if(!st)continue;
        cage.points=mesh.numVertices();
        auto keyOf=[](int a,int b){return (uint64_t(std::min(a,b))<<32)|uint32_t(std::max(a,b));};
        std::unordered_map<uint64_t,std::pair<int,int>> owners;
        const int n=mesh.numEdges();
        for(int e=0;e<n;++e){
            if(mesh.isEdgeSmooth(e,&st)||!st)continue;
            int2 pair;
            if(mesh.getEdgeVertices(e,pair))owners.emplace(keyOf(pair[0],pair[1]),std::make_pair(-1,-1));
        }
        if(owners.empty())continue;
        MIntArray counts,indices;
        if(!mesh.getVertices(counts,indices))continue;
        unsigned cursor=0;
        for(unsigned f=0;f<counts.length();++f){
            const int count=counts[f];
            for(int i=0;i<count;++i){
                auto found=owners.find(keyOf(indices[cursor+i],indices[cursor+(i+1)%count]));
                if(found==owners.end())continue;
                auto& faces=found->second;
                (faces.first<0?faces.first:faces.second)=int(f);
            }
            cursor+=count;
        }
        for(const auto& edge:owners){
            auto faces=edge.second;
            if(faces.second<0)continue;
            int ids[]={int(edge.first>>32),int(edge.first&0xffffffffu)};
            int primary=entry.fullBucket,other=primary;
            if(primary<0&&cage.level>0&&!entry.partialBuckets.empty()){
                // Maya subdivision changes face IDs. Use a common line target
                // for the fast pass. Vector mode retains face-wise provenance.
                primary=entry.partialBuckets.front().bucketIdx;
            }
            if(primary<0){
                for(auto& part:entry.partialBuckets){
                    if(part.containsFace(faces.first))primary=part.bucketIdx;
                    if(part.containsFace(faces.second))other=part.bucketIdx;
                }
            }
            cage.pairs.push_back({ids[0],ids[1],(id<<16)|(primary&65535u),(id<<16)|(other&65535u)});
        }
        if(cage.pairs.empty())continue;
        if(patch)cage.append(*patch,std::addressof(mesh),local);
        else if(gRtxDynamicMeshKeys.count(key)||gRtxRigidAnimKeys.count(key))
            animatedCages.push_back(std::move(cage));
        else cage.append(fixed,std::addressof(mesh));
    }
    if(only)return;
    live::Stream out(gViewerDir/"hardStatic",false);
    out.vec(fixed);
}

struct ViewerGeometry {
    decltype(gRtxDynBindings) bindings;
    decltype(gRtxDynVerts) vertices;
    decltype(gRtxLiveRigidMeshes) rigid;
    decltype(gRtxLiveMeshLights) lights;
    decltype(gRtxLiveProxies) proxies;
    decltype(gRtxLiveInstancers) instancers;
    std::vector<CageEdges> cages;
    void swap(){
        cages.swap(animatedCages);
        bindings.swap(gRtxDynBindings);vertices.swap(gRtxDynVerts);
        rigid.swap(gRtxLiveRigidMeshes);lights.swap(gRtxLiveMeshLights);
        proxies.swap(gRtxLiveProxies);instancers.swap(gRtxLiveInstancers);
    }
};
static ViewerGeometry viewerGeometry;
static std::unordered_map<int,ViewerGeometry> variantStreams;

struct ViewerScope {
    bool enabled=gRtxEnabled,toon=gRtxHandlesAiToon;
    int mode=gRtxForcePlaybackMode;
    ViewerScope(){
        gRtxAsync.waitIdle();
        gLiveCapture=gRtxEnabled=gRtxHandlesAiToon=true;
        gRtxForcePlaybackMode=1;
        ++gFrameCounter;
        gActiveBuckets.swap(gPendingBuckets);
        gActiveMeshMap.swap(gPendingMeshMap);
    }
    ~ViewerScope(){
        gActiveBuckets.swap(gPendingBuckets);
        gActiveMeshMap.swap(gPendingMeshMap);
        gRtxForcePlaybackMode=mode;
        gLiveCapture=false;gRtxEnabled=enabled;gRtxHandlesAiToon=toon;
    }
};

// Feature probe: older Maya plug-ins must never receive a new phase.
extern "C" __declspec(dllexport) int rp_live_object_frames(){return 1;}

extern "C" __declspec(dllexport) const char* rp_live(const wchar_t* folder,const char* panel,
        const char* camera,int phase,int index,double aspect) {
    static std::string error;
    static std::vector<reatoon_rtx::RtxMaterial> sampleMaterials;
    try {
        if(phase==0||phase==3){sampleMaterials.clear();variantStreams.clear();}
        if(phase==3){viewerObjectPaths.clear();viewerMovingIds.clear();viewerObjectKeys.clear();gViewerStaticRecords.clear();gViewerStaticMaterials.clear();viewerGeometry={};gViewerLook={};gViewerExtra.clear();gViewerSlots={};gViewerDir.clear();return "";}
        if(phase==8||phase==15){
            // Independent camera stream. Never borrow or refresh mesh bindings.
            live::Stream out(live::Path(folder)/"camera.tmp",false);
            std::vector<reatoon_rtx::RtxFrameParams> cameras;
            if(phase==8)cameras.push_back(viewerCamera(camera,aspect));
            else{
                std::istringstream spec(camera);
                int first,last;
                std::string name;
                if(!(spec>>first>>last)||last<first)throw std::runtime_error("Invalid camera range");
                std::getline(spec,name);std::getline(spec,name);
                for(int f=first;f<=last;++f){
                    MDGContextGuard context{MDGContext(MTime(f,MTime::uiUnit()))};
                    cameras.push_back(viewerCamera(name.c_str(),aspect));
                }
            }
            out.vec(cameras);
            return "";
        }
        if(phase==5){
            viewerGeometry={};
            viewerGeometry.swap();
            gRtxUploadedHasAnyMesh=gRtxHasBaseLayout=false;
            return "";
        }
        if(phase==9){
            // Still shots have no per-frame bindings. Refresh just the changed
            // vertex ranges and let the viewer rebuild its own acceleration data.
            live::Stream out(live::Path(folder)/"shape.tmp",false);
            std::istringstream names(camera);
            std::string name;
            while(std::getline(names,name)){
                const auto rec=gViewerStaticRecords.find(name);
                if(rec==gViewerStaticRecords.end())throw std::runtime_error("Static mesh layout changed. Rebuild viewer cache.");
                const auto& e=rec->second;
                const auto& r=e.range;
                reatoon_rtx::RtxGeometryGroup grp;
                if(!e.path.isValid() || !extractMeshToRtxGroup(e.path,r.fullBucket,e.buckets.empty()?nullptr:&e.buckets,
                        gViewerStaticMaterials,grp,nullptr,nullptr,r.objId))
                    throw std::runtime_error("Missing live mesh. Rebuild viewer cache.");
                // Full material assignments have a contiguous triangle span.
                // A resized mesh shifts subsequent ranges in the viewer only.
                uint32_t kind=r.isPartial?0u:r.opaque?1u:2u;
                if(kind && (r.opaque ? (grp.opaqueTriMats.empty() || !grp.nonOpaqueTriMats.empty())
                                      : (grp.nonOpaqueTriMats.empty() || !grp.opaqueTriMats.empty())))
                    throw std::runtime_error("Changed mesh opacity routing. Rebuild viewer cache.");
                if(!kind && grp.vertices.size()!=r.vertCount)
                    throw std::runtime_error("Changed per-face mesh topology. Rebuild viewer cache.");
                auto slot=r.groupSlot, start=r.localVertStart, count=r.vertCount;
                out.pod(slot);out.pod(start);out.pod(count);out.pod(kind);out.vec(grp.vertices);
                if(kind){
                    auto tri=r.localTriStart,n=r.triCount;
                    out.pod(tri);out.pod(n);
                    out.vec(r.opaque?grp.opaqueIndices:grp.nonOpaqueIndices);
                    out.vec(r.opaque?grp.opaqueTriMats:grp.nonOpaqueTriMats);
                }
            }
            uint32_t end=~0u;out.pod(end);
            return "";
        }
        const bool patchFrame=phase==16;
        if(patchFrame)phase=6;
        ViewerScope scope;
        struct Borrow {
            ViewerGeometry* geometry;
            explicit Borrow(ViewerGeometry* stream):geometry(stream){if(geometry)geometry->swap();}
            ~Borrow(){if(geometry)geometry->swap();}
        } borrow(phase==6?(variantStreams.count(index)?&variantStreams.at(index):&viewerGeometry):nullptr);
        if(phase==6)phase=1;
        if(phase==7)phase=4;
        auto outputDir=live::Path(folder);
        struct RestoreDir {
            live::Path old;
            ~RestoreDir(){gViewerDir=old;}
        } restoreDir{phase==0?outputDir:gViewerDir};
        gViewerDir=outputDir;
        if(phase==0){
            gViewerDir=folder;
            std::ofstream(gViewerDir/"lineLayout")<<sizeof(reatoon_rtx::RtxFrameParams);
            gViewerLook={};
            gRtxUploadedHasAnyMesh=gRtxHasBaseLayout=gRtxHasUploadFailure=false;
            gRtxUploadedRev=~0u;
            updateDirectionalLights();updatePbrLightsAndSky();
            if(!syncRtxSceneFromMaya(MString(panel),false,{})||!std::filesystem::exists(gViewerDir/"base"))
                throw std::runtime_error("No visible RTX geometry in scene");
            captureCages();
            viewerMovingIds.clear();
            std::ofstream kinds(gViewerDir/"motionKinds");
            for(size_t id=1;id<viewerObjectKeys.size();++id){
                auto key=viewerObjectKeys[id];
                if(gRtxRigidAnimKeys.count(key)||gRtxDynamicMeshKeys.count(key))
                    viewerMovingIds.push_back(uint32_t(id));
                kinds<<id<<" "<<(gRtxRigidAnimKeys.count(key)?1:gRtxDynamicMeshKeys.count(key)?2:0)<<"\n";
            }
            // A material reassignment can reuse the motion stream only if the
            // ordered bindings (including UV/displacement routing) still match.
            if(gRtxLiveMeshLights.empty() && gRtxLiveInstancers.empty() && gRtxLiveProxies.empty()){
                live::Stream layout(gViewerDir/"motionLayout",false);
                uint64_t n=gRtxDynBindings.size();layout.pod(n);
                for(auto& b:gRtxDynBindings){
                    layout.pod(b.key);layout.pod(b.groupSlot);layout.pod(b.globalDynVertOffset);
                    layout.pod(b.vertCount);layout.pod(b.smoothSig);layout.pod(b.dispHash);
                    layout.pod(b.meshDispAttrHash);layout.vec(b.uvSet0);layout.vec(b.uvSet1);
                    layout.vec(b.cornerVertIds);layout.vec(b.cornerNormIds);layout.vec(b.cornerRawNormIds);
                    layout.vec(b.cornerUvIds);layout.vec(b.cornerUv1Ids);
                }
                for(auto& cage:animatedCages){
                    layout.pod(cage.points);layout.pod(cage.level);
                    layout.vec(cage.pairs);
                }
                n=gRtxLiveRigidMeshes.size();layout.pod(n);
                for(auto& r:gRtxLiveRigidMeshes){
                    layout.pod(r.key);layout.pod(r.instMeshIdx);layout.pod(r.overrideMatIdx);layout.pod(r.dispHash);
                }
            }
        } else if(phase==1||phase==4){
            // Retain the normal stream across a one-frame change in triangulation.
            struct Restore {
                decltype(gRtxDynBindings) bindings;
                decltype(gRtxDynVerts) verts;
                ~Restore(){
                    if(gViewerVariant==INT_MIN)return;
                    gRtxDynBindings.swap(bindings);
                    gRtxDynVerts.swap(verts);
                    gViewerVariant=INT_MIN;
                }
            } restore;
            if(phase==4){
                gViewerVariant=index;
                gRtxDynBindings.swap(restore.bindings);
                gRtxDynVerts.swap(restore.verts);
                gRtxUploadedHasAnyMesh=gRtxHasBaseLayout=gRtxHasUploadFailure=false;
                if(!syncRtxSceneFromMaya(MString(panel),false,{}))
                    throw std::runtime_error("Cannot extract new topology");
            }
            bool pos=false,uv=false,unknown=false;
            uint32_t offset=0,count=0;
            uint64_t hash=0;
            // Reuse untouched object spans from this exact frame, never from
            // the previously sampled time. Keep the working pose and its
            // binding hashes together for subsequent full evaluations.
            std::unordered_set<unsigned long long> changed;
            std::vector<reatoon_rtx::RtxVertex> prior;
            std::vector<reatoon_rtx::RtxInstanceDesc> priorInstances;
            std::vector<live::HardEdge> priorEdges;
            std::vector<live::OslPose> poses;
            if(patchFrame){
                if(variantStreams.count(index))
                    throw std::runtime_error("Nonuniform object layout");
                std::istringstream ids(camera);
                uint32_t id;
                while(ids>>id){
                    if(!id||id>=viewerObjectKeys.size())throw std::runtime_error("Unknown object slot");
                    changed.insert(viewerObjectKeys[id]);
                }
                if(changed.empty())throw std::runtime_error("No changed objects");
                live::Stream src(live::framePath(restoreDir.old,index),true);
                std::vector<reatoon_rtx::RtxFrameParams> unused;
                src.vec(unused);src.vec(prior);src.vec(priorInstances);src.vec(priorEdges);
                if(src.hasTail())src.bounded(poses,kMaxRtxLightLinkObjs);
                if(prior.size()!=gRtxDynVerts.size()||priorInstances.size()<gRtxLiveRigidMeshes.size())
                    throw std::runtime_error("Incompatible object layout");
            }
            const auto* filter=patchFrame?&changed:nullptr;
            if(phase!=4 && updateMeshBindingsCpu(gRtxDynBindings,gRtxDynVerts,{},false,pos,uv,offset,count,false,nullptr,nullptr,filter)<0)
                throw std::runtime_error("Changing topology unsupported");
            std::vector<reatoon_rtx::RtxInstanceDesc> inst;
            collectLiveInstances(inst,hash,unknown,filter,patchFrame?&priorInstances:nullptr);
            if(unknown)throw std::runtime_error("Unknown instance prototype");
            live::Stream out(live::framePath(gViewerDir,index),false);
            std::vector<reatoon_rtx::RtxFrameParams> cameras;
            std::istringstream names(panel); // phase 16 uses panel for camera paths
            if(!patchFrame)names.str(camera);
            std::string name;
            while(std::getline(names,name)){
                if(name.empty())continue;
                cameras.push_back(viewerCamera(name.c_str(),aspect));
            }
            if(cameras.empty())throw std::runtime_error("No perspective cameras");
            if(patchFrame){
                for(const auto& b:gRtxDynBindings)if(changed.count(b.key)){
                    auto start=b.globalDynVertOffset;
                    std::copy_n(gRtxDynVerts.begin()+start,b.vertCount,prior.begin()+start);
                }
            }
            out.vec(cameras);out.vec(patchFrame?prior:gRtxDynVerts);out.vec(inst);
            std::vector<live::HardEdge> dynamic;
            size_t edge=0;
            for(const auto& cage:animatedCages){
                if(!patchFrame){cage.append(dynamic);continue;}
                const auto id=cage.pairs.front().info>>16;
                const auto first=edge;
                while(edge<priorEdges.size() && (priorEdges[edge].info>>16)==id)++edge;
                if(id>=viewerObjectKeys.size())throw std::runtime_error("Invalid cage slot");
                if(changed.count(viewerObjectKeys[id]))cage.append(dynamic);
                else dynamic.insert(dynamic.end(),priorEdges.begin()+first,priorEdges.begin()+edge);
            }
            if(edge!=priorEdges.size())throw std::runtime_error("Incompatible edge layout");
            out.vec(dynamic);
            // Static object transforms stay in the look. Only animated meshes
            // require a per-frame override, in the original object order.
            // A user can connect their first OSL after the animation was
            // cached. Keep these sparse transforms even in a plain first look.
            if(!viewerMovingIds.empty()){
                poses.resize(viewerMovingIds.size());
                for(size_t i=0;i<poses.size();++i){
                    auto& p=poses[i];
                    const auto id=viewerMovingIds[i];
                    if(patchFrame&&p.id==id&&!changed.count(viewerObjectKeys.at(id)))continue;
                    p.id=id;
                    packOslPose(viewerObjectPaths.at(id),p.inv,p.world);
                }
                out.bounded(poses,kMaxRtxLightLinkObjs);
            }
            out.file.close();
            if(phase==4){
                auto& variant=variantStreams[index];
                variant.cages=animatedCages;
                variant.bindings.swap(gRtxDynBindings);
                variant.vertices.swap(gRtxDynVerts);
                variant.rigid=gRtxLiveRigidMeshes;
                variant.lights=gRtxLiveMeshLights;
                variant.proxies=gRtxLiveProxies;
                variant.instancers=gRtxLiveInstancers;
            }
        } else {
            if(phase==13){
                // Ordinary light add/remove: Maya has already enumerated lights.
                // Keep mesh translators and skip a second full DAG traversal.
                std::vector<MDagPath> lights;
                for(auto& p:gCachedPbrLightPaths)if(p.isValid()&&p.node().hasFn(MFn::kMesh))lights.push_back(p);
                gCachedDirLightPaths.clear();
                std::istringstream paths(camera);std::string name;
                while(std::getline(paths,name)){
                    MSelectionList selection;MDagPath p;
                    if(!selection.add(utf8ToMString(name))||!selection.getDagPath(0,p))continue;
                    lights.push_back(p);
                    if(p.node().hasFn(MFn::kDirectionalLight))gCachedDirLightPaths.push_back(p);
                }
                gCachedPbrLightPaths.swap(lights);
                gCachedDirLightRev=gCachedPbrLightRev=gBucketRevision;
                gCachedDirLightFrame=gCachedPbrLightFrame=gFrameCounter;
            }
            if(phase!=10 && phase!=11 && phase!=12 && phase!=14){updateDirectionalLights();updatePbrLightsAndSky();}
            reatoon_rtx::RtxSceneUpload u;
            // Sampling a changed deforming object needs material classification
            // only. Never traverse textures or rebuild light state per sample.
            if(phase==14)u.materials=sampleMaterials;
            else{
                buildRtxMaterialsAndTextures(u.materials,u.textures);
                sampleMaterials=u.materials;
            }
            if(!gViewerSlots.fits(u.materials.size(),!gViewerExtra.empty()))
                throw std::runtime_error("Material layout changed. Rebuild viewer cache.");
            if(phase==12||phase==14){
                auto routes=phase==14?std::vector<int32_t>{}:gViewerLook.routing;
                if(phase==12)routes.resize(viewerObjectKeys.size(),-1);
                std::istringstream rows(camera);
                int first,last;
                if(!(rows>>first>>last))throw std::runtime_error("Invalid edit header");
                uint32_t id,kind;
                int slot;
                std::string name;
                std::unique_ptr<live::Stream> patch;
                while(rows>>id>>kind>>slot){
                    std::getline(rows,name);
                    if(id==0||id>=viewerObjectKeys.size()||kind>2||slot>=int(u.materials.size()))
                        throw std::runtime_error("Invalid material assignment");
                    if(phase==12)routes[id]=slot;
                    if(slot>=0)continue;
                    MSelectionList selection;
                    MeshMaterialLookup entry;
                    if(!selection.add(utf8ToMString(name.substr(1)))||!selection.getDagPath(0,entry.dagPath))
                        throw std::runtime_error("Missing edited mesh");
                    auto path=entry.dagPath;
                    MFnMesh fn(path);
                    MObjectArray shaders;MIntArray faces;
                    if(!fn.getConnectedShaders(path.instanceNumber(),shaders,faces))
                        throw std::runtime_error("Missing face assignments");
                    for(unsigned i=0;i<shaders.length();++i){
                        std::string sg=MFnDependencyNode(shaders[i]).name().asUTF8();
                        int idx=-1;
                        for(size_t j=0;j<gActiveBuckets.size();++j)
                            if(gActiveBuckets[j]&&gActiveBuckets[j]->name==sg){idx=int(j);break;}
                        if(idx<0)throw std::runtime_error("Unknown live material "+sg);
                        if(shaders.length()==1)entry.fullBucket=idx;
                        else entry.partialBuckets.push_back({idx,MObject::kNullObj,{}});
                    }
                    if(entry.fullBucket<0)for(unsigned f=0;f<faces.length();++f)
                        if(faces[f]>=0&&unsigned(faces[f])<shaders.length())entry.partialBuckets[faces[f]].faces.push_back(static_cast<int>(f));
                    if(!patch)patch.reset(new live::Stream(gViewerDir/"edit.tmp",false));
                    patch->pod(id);patch->pod(kind);patch->pod(slot);
                    auto extract=[&](bool full){
                        reatoon_rtx::RtxGeometryGroup group;
                        if(!extractMeshToRtxGroup(path,entry.fullBucket,&entry.partialBuckets,u.materials,
                                group,nullptr,kind==1?&MMatrix::identity:nullptr,id))
                            throw std::runtime_error("Cannot extract "+name);
                        if(full)patch->group(group);
                        else patch->vec(group.vertices);
                        std::vector<live::HardEdge> edges;
                        captureCages(id,&entry,&edges,kind==1);
                        patch->vec(edges);
                    };
                    if(phase==14){
                        // One mesh and one sample per idle slice. Keep the original frame stream intact.
                        MDGContextGuard context{MDGContext(MTime(first,MTime::uiUnit()))};
                        extract(false);
                        patch.reset();
                        auto dest=gViewerDir/("sample_"+std::to_string(index)+"_"+std::to_string(id)+"_"+std::to_string(first));
                        std::filesystem::rename(gViewerDir/"edit.tmp",dest);
                        return "";
                    }
                    extract(true);
                }
                if(patch){
                    uint32_t end=0;patch->pod(end);patch.reset();
                    std::filesystem::rename(gViewerDir/"edit.tmp",gViewerDir/("edit"+std::to_string(index)));
                }
                gViewerLook.routing.swap(routes);
            }
            if(phase==11){
                auto routes=gViewerLook.routing;
                routes.resize(viewerObjectKeys.size(),-1);
                for(size_t id=1;id<routes.size();++id){
                    auto it=gActiveMeshMap.find(viewerObjectKeys[id]);
                    if(it==gActiveMeshMap.end())continue;
                    routes[id]=it->second.fullBucket;
                }
                gViewerLook.routing.swap(routes);
            }
            if(u.materials.size()!=gViewerSlots.original && gViewerLook.routing.empty())
                throw std::runtime_error("Material layout changed. Rebuild viewer cache.");
            gViewerSlots.pad(u.materials);
            u.materials.insert(u.materials.end(),gViewerExtra.begin(),gViewerExtra.end());
            if(phase==10 || phase==11 || phase==12){
                // Shader-only edits retain the last complete lighting snapshot.
                viewerImager();
                gViewerLook.toon=gRtxActiveToonData;
                captureViewerOsl();
                gViewerLook.sync(gViewerDir,index,u,gRtxSkyW,gRtxSkyH,&gRtxSkyRgba);
            }else saveViewerLook(u,index);
        }
        return "";
    } catch(const std::exception& e){error=e.what();return error.c_str();}
}
