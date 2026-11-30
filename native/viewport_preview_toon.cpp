// Real-time Arnold aiToon surface shading inside ReaPencil Preview (MRenderOverride).
// Avoids MtoA drawdb conflicts by using MSceneRender + shaderOverride() + objectSetOverride().
// Stage 2 Optimized:
//   - Single consolidated ToonScenePass (1 MSceneRender instead of N per-material passes)
//     using O(1) MRenderItem -> material lookup in preDraw (eliminates multi-pass selection freeze!)
//   - Smart directional ShadowDepthPass caching (skips 4096 shadow render when light & scene are static)
//   - Zero per-frame Python execution on clean frames (driven by dirty flag from Maya callbacks)

#define NOMINMAX
#include <windows.h>
#include <GL/gl.h>
#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <memory>
#include <sstream>
#include <string>
#include <thread>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include <maya/M3dView.h>
#include <maya/MBoundingBox.h>
#include <maya/MDagPath.h>
#include <maya/MDrawContext.h>
#include <maya/MFnCamera.h>
#include <maya/MFnDagNode.h>
#include <maya/MFnDependencyNode.h>
#include <maya/MFnLight.h>
#include <maya/MFnMesh.h>
#include <maya/MFnPlugin.h>
#include <maya/MFnSingleIndexedComponent.h>
#include <maya/MFrameContext.h>
#include <maya/MGeometryExtractor.h>
#include <maya/MGlobal.h>
#include <maya/MHWGeometry.h>
#include <maya/MIntArray.h>
#include <maya/MItDag.h>
#include <maya/MMatrix.h>
#include <maya/MObjectHandle.h>
#include <maya/MPlug.h>
#include <maya/MPoint.h>
#include <maya/MRenderTargetManager.h>
#include <maya/MSelectionList.h>
#include <maya/MShaderManager.h>
#include <maya/MStateManager.h>
#include <maya/MTextureManager.h>
#include <maya/MVector.h>
#include <maya/MViewport2Renderer.h>

using namespace MHWRender;

namespace {

static const char* kOverrideName = "reaPencilPreview";
static const char* kOverrideUiName = "ReaPencil Preview";

struct LightSlot {
    float dirFlags[4] = {0.42f, 0.41f, 0.81f, 3.0f};
    float colorLum[4] = {1.0f, 1.0f, 1.0f, 1.0f};
    bool castShadows = true;
    float shadowDensity = 1.0f;
};

struct MaterialParams {
    int toonMode = 0;           // 0 = direct aiToon, 1 = layered aiMatte/aiLayerRgba
    float baseWeight = 1.0f;
    float baseColor[4] = {0.8f, 0.8f, 0.8f, 1.0f};
    float indirectDiffuse = 0.0f;

    float shadowColor[4] = {0.4f, 0.4f, 0.4f, 1.0f};
    float shadowMix = 1.0f;
    int shadowInvert = 1;

    float specWeight = 0.0f;
    float specColor[4] = {1.0f, 1.0f, 1.0f, 1.0f};
    float specRoughness = 0.2f;
    float specAnisotropy = 0.0f;
    float specRotation = 0.0f;
    float highlightMix = 0.0f;

    float rimWeight = 0.0f;
    float rimColor[4] = {1.0f, 1.0f, 1.0f, 1.0f};
    float rimWidth = 0.2f;
    float rimTint = 0.0f;

    float emissionWeight = 0.0f;
    float emissionColor[4] = {0.0f, 0.0f, 0.0f, 1.0f};
    int clampOutput = 0;

    int baseTexId = -1;
    int shadowTexId = -1;
    int baseRampTexId = -1;
    int specRampTexId = -1;
    int shadowFacingTexId = -1;
    int highlightFacingTexId = -1;
    int highlightSource = 0;
    int highlightTexId = -1;
    int opacityTexId = -1;
    int opacitySource = 0;
    int projTexId = -1;
    int projTarget = 0;
    MMatrix projMatrix;
    bool isTransparent = false;
};

struct TextureSlot {
    std::vector<float> rgba;
    std::vector<uint8_t> r8;
    bool isMaskR8 = false;
    unsigned width = 0;
    unsigned height = 0;
    unsigned revision = 0;
    unsigned uploaded = ~0u;
    MTexture* texture = nullptr;
};

static unsigned long long dagPathKey(const MDagPath& path) {
    return (static_cast<unsigned long long>(MObjectHandle(path.node()).hashCode()) << 32) | path.instanceNumber();
}

struct ToonBucket {
    std::string name;
    MaterialParams params;
    MSelectionList selection;
    bool hasPartialFaces = false;
};

// Fast per-mesh / per-face-component lookup for single-pass & multi-shader Toon passes
struct MeshMaterialLookup {
    MDagPath dagPath;
    int fullBucket = -1; // >= 0 if entire mesh uses one toon bucket
    struct FaceRangeBucket {
        int bucketIdx = -1;
        MObject comp;
        std::unordered_set<int> faces;
    };
    std::vector<FaceRangeBucket> partialBuckets;
    std::unordered_map<unsigned, int> compCache; // MObjectHandle(shadingComponent).hashCode() -> bucketIdx
};

// Minimal OpenGL 4.1 Core Profile function loader for MultiShaderToonPass
#ifndef GL_ARRAY_BUFFER
#define GL_ARRAY_BUFFER 0x8892
#define GL_ELEMENT_ARRAY_BUFFER 0x8893
#define GL_STATIC_DRAW 0x88E4
#define GL_DYNAMIC_DRAW 0x88E8
#define GL_CURRENT_PROGRAM 0x8B8D
#define GL_ACTIVE_ATTRIBUTES 0x8B89
#define GL_VERTEX_ARRAY_BINDING 0x85B5
#define GL_ARRAY_BUFFER_BINDING 0x8894
#define GL_ELEMENT_ARRAY_BUFFER_BINDING 0x8895
#endif
typedef ptrdiff_t GLsizeiptrRP;
typedef char GLcharRP;

struct GlApi {
    void (APIENTRY* genVertexArrays)(GLsizei, GLuint*) = nullptr;
    void (APIENTRY* deleteVertexArrays)(GLsizei, const GLuint*) = nullptr;
    void (APIENTRY* bindVertexArray)(GLuint) = nullptr;
    void (APIENTRY* genBuffers)(GLsizei, GLuint*) = nullptr;
    void (APIENTRY* deleteBuffers)(GLsizei, const GLuint*) = nullptr;
    void (APIENTRY* bindBuffer)(GLenum, GLuint) = nullptr;
    void (APIENTRY* bufferData)(GLenum, GLsizeiptrRP, const void*, GLenum) = nullptr;
    void (APIENTRY* enableVertexAttribArray)(GLuint) = nullptr;
    void (APIENTRY* disableVertexAttribArray)(GLuint) = nullptr;
    void (APIENTRY* vertexAttribPointer)(GLuint, GLint, GLenum, GLboolean, GLsizei, const void*) = nullptr;
    void (APIENTRY* vertexAttrib2f)(GLuint, GLfloat, GLfloat) = nullptr;
    void (APIENTRY* vertexAttrib3f)(GLuint, GLfloat, GLfloat, GLfloat) = nullptr;
    void (APIENTRY* getProgramiv)(GLuint, GLenum, GLint*) = nullptr;
    void (APIENTRY* getActiveAttrib)(GLuint, GLuint, GLsizei, GLsizei*, GLint*, GLenum*, GLcharRP*) = nullptr;
    GLint (APIENTRY* getAttribLocation)(GLuint, const GLcharRP*) = nullptr;
    bool loaded = false;

    bool ensure() {
        if (loaded) return genVertexArrays != nullptr;
        auto load = [](const char* name) -> void* {
            return reinterpret_cast<void*>(wglGetProcAddress(name));
        };
        genVertexArrays = reinterpret_cast<decltype(genVertexArrays)>(load("glGenVertexArrays"));
        deleteVertexArrays = reinterpret_cast<decltype(deleteVertexArrays)>(load("glDeleteVertexArrays"));
        bindVertexArray = reinterpret_cast<decltype(bindVertexArray)>(load("glBindVertexArray"));
        genBuffers = reinterpret_cast<decltype(genBuffers)>(load("glGenBuffers"));
        deleteBuffers = reinterpret_cast<decltype(deleteBuffers)>(load("glDeleteBuffers"));
        bindBuffer = reinterpret_cast<decltype(bindBuffer)>(load("glBindBuffer"));
        bufferData = reinterpret_cast<decltype(bufferData)>(load("glBufferData"));
        enableVertexAttribArray = reinterpret_cast<decltype(enableVertexAttribArray)>(load("glEnableVertexAttribArray"));
        disableVertexAttribArray = reinterpret_cast<decltype(disableVertexAttribArray)>(load("glDisableVertexAttribArray"));
        vertexAttribPointer = reinterpret_cast<decltype(vertexAttribPointer)>(load("glVertexAttribPointer"));
        vertexAttrib2f = reinterpret_cast<decltype(vertexAttrib2f)>(load("glVertexAttrib2f"));
        vertexAttrib3f = reinterpret_cast<decltype(vertexAttrib3f)>(load("glVertexAttrib3f"));
        getProgramiv = reinterpret_cast<decltype(getProgramiv)>(load("glGetProgramiv"));
        getActiveAttrib = reinterpret_cast<decltype(getActiveAttrib)>(load("glGetActiveAttrib"));
        getAttribLocation = reinterpret_cast<decltype(getAttribLocation)>(load("glGetAttribLocation"));
        loaded = (genVertexArrays && deleteVertexArrays && bindVertexArray &&
                  genBuffers && deleteBuffers && bindBuffer && bufferData &&
                  enableVertexAttribArray && disableVertexAttribArray && vertexAttribPointer &&
                  vertexAttrib2f && vertexAttrib3f && getProgramiv && getActiveAttrib && getAttribLocation);
        return loaded;
    }
};
static GlApi gGl;

struct MultiShaderSubDraw {
    int bucketIdx = -1;
    GLuint ebo = 0;
    unsigned indexCount = 0;
    bool isTransparent = false;
};

struct MultiShaderGpuMesh {
    MDagPath dagPath;
    unsigned bucketRev = ~0u;
    unsigned geomGen = ~0u;
    int smoothMode = -1;
    int smoothLevel = -1;
    unsigned vertexCount = 0;
    bool hasNormal = false;
    bool hasUv = false;
    MPoint bboxMin, bboxMax;
    GLuint vao = 0;
    GLuint vboPos = 0;
    GLuint vboNorm = 0;
    GLuint vboUv = 0;
    GLint boundProg = -1;
    GLint boundLocPos = -1;
    GLint boundLocNorm = -1;
    GLint boundLocUv = -1;
    std::vector<MultiShaderSubDraw> draws;

    void releaseGl() {
        if (!gGl.loaded) {
            vao = vboPos = vboNorm = vboUv = 0;
            draws.clear();
            boundProg = -1;
            return;
        }
        for (auto& d : draws) {
            if (d.ebo) gGl.deleteBuffers(1, &d.ebo);
        }
        draws.clear();
        if (vboPos) { gGl.deleteBuffers(1, &vboPos); vboPos = 0; }
        if (vboNorm) { gGl.deleteBuffers(1, &vboNorm); vboNorm = 0; }
        if (vboUv) { gGl.deleteBuffers(1, &vboUv); vboUv = 0; }
        if (vao) { gGl.deleteVertexArrays(1, &vao); vao = 0; }
        boundProg = -1;
        boundLocPos = boundLocNorm = boundLocUv = -1;
    }
    ~MultiShaderGpuMesh() { releaseGl(); }
};

struct ShadowTargets {
    MRenderTarget* color = nullptr;  // kR32_FLOAT (linear depth [0..1])
    MRenderTarget* depth = nullptr;  // kD24S8 (hardware Z-buffer)
    MRenderTarget* list[2] = {nullptr, nullptr};
    unsigned size = 0;

    void release() {
        auto renderer = MRenderer::theRenderer();
        auto mgr = renderer ? renderer->getRenderTargetManager() : nullptr;
        if (color && mgr) mgr->releaseRenderTarget(color);
        if (depth && mgr) mgr->releaseRenderTarget(depth);
        color = nullptr;
        depth = nullptr;
        list[0] = nullptr;
        list[1] = nullptr;
        size = 0;
    }

    bool ensure(unsigned targetSize) {
        if (size == targetSize && color && depth) return true;
        auto renderer = MRenderer::theRenderer();
        auto mgr = renderer ? renderer->getRenderTargetManager() : nullptr;
        if (!mgr || targetSize < 256 || targetSize > 4096) return false;

        MRenderTargetDescription cDesc("ReaPencilToonShadowColor", targetSize, targetSize, 1, kR32_FLOAT, 0, false);
        MRenderTargetDescription dDesc("ReaPencilToonShadowDepth", targetSize, targetSize, 1, kD24S8, 0, false);

        if (color) {
            if (!color->updateDescription(cDesc)) { release(); }
        }
        if (depth) {
            if (!depth->updateDescription(dDesc)) { release(); }
        }
        if (!color) color = mgr->acquireRenderTarget(cDesc);
        if (!depth) depth = mgr->acquireRenderTarget(dDesc);
        if (!color || !depth) {
            release();
            return false;
        }
        list[0] = color;
        list[1] = depth;
        size = targetSize;
        return true;
    }
};

// Global state owned by this plugin (accessed from Python via ctypes C ABI)
static std::string gShaderPath;

static MString utf8ToMString(const std::string& utf8) {
    if (utf8.empty()) return MString();
    int wlen = MultiByteToWideChar(CP_UTF8, 0, utf8.c_str(), -1, nullptr, 0);
    if (wlen <= 0) return MString(utf8.c_str());
    std::wstring wide(static_cast<size_t>(wlen), L'\0');
    MultiByteToWideChar(CP_UTF8, 0, utf8.c_str(), -1, &wide[0], wlen);
    return MString(wide.c_str());
}

static bool gToonEnabled = true;
static bool gShadowsEnabled = true;
static unsigned gShadowRes = 2048;
static bool gAlphaMode = false;
static bool gPythonNeedsSetup = true; // Only call Python on_setup when dirty or helper needed!
static unsigned gFrameCounter = 0;
static unsigned gShadowRenders = 0;
static unsigned gMixedBatchCount = 0;
static unsigned gBucketRevision = 0;
static unsigned gUploadedRevision = ~0u;
static unsigned gSceneGeomGeneration = 0;
static std::string gLastError;

static std::vector<TextureSlot> gTextures;
static std::vector<std::unique_ptr<ToonBucket>> gPendingBuckets;
static std::vector<std::unique_ptr<ToonBucket>> gActiveBuckets;
static std::unordered_map<unsigned long long, MeshMaterialLookup> gPendingMeshMap;
static std::unordered_map<unsigned long long, MeshMaterialLookup> gActiveMeshMap;
static MSelectionList gPendingToonObjects;
static MSelectionList gActiveToonObjects;
static MSelectionList gActiveOpaqueToonObjects;
static MSelectionList gActiveTransparentToonObjects;
static MSelectionList gShadowCasterObjects;
static bool gHasOpaqueToon = false;
static bool gHasTransparentToon = false;
static bool gHasMultiShaderOpaque = false;
static bool gHasMultiShaderTransparent = false;
static bool gInInteractionThisFrame = false;
static bool gTransparentPassActive = false;
static MSelectionList gNonToonObjects;
static bool gHasNonToonObjects = false;

// Single shared shader for consolidated single-pass ToonScenePass
static MShaderInstance* gToonShader = nullptr;
// Dedicated shader (no preDraw callback) for per-face multi-shader meshes
static MShaderInstance* gMultiFaceShader = nullptr;
static std::unordered_map<unsigned long long, std::unique_ptr<MultiShaderGpuMesh>> gMultiShaderMeshes;
static int gLastBoundBucket = -2;
static unsigned gLastFrameLightBound = ~0u;

// Fallback per-bucket shaders ONLY if Maya ever merges different materials into one draw call
static bool gForceMultiPass = false;
static std::unordered_map<MShaderInstance*, int> gShaderToBucketIdx;
static std::vector<MShaderInstance*> gMultiShaders;

static int gLightCount = 0;
static LightSlot gLights[4];

// Directional shadow map runtime state + caching
static ShadowTargets gShadowTargets;
static MShaderInstance* gShadowShader = nullptr;
static MMatrix gShadowView;
static MMatrix gShadowProj;
static MMatrix gShadowViewProj;
static float gShadowParams[4] = {0.05f, 100.0f, 1.0f / 4096.0f, 1.0f};
static bool gShadowReadyThisFrame = false;
static bool gShadowMapValid = false;
static bool gShadowEverRendered = false;
static float gCachedLightDir[3] = {0.0f, 0.0f, 0.0f};
static unsigned gCachedShadowRes = 0;
static unsigned gCachedShadowGeomGen = ~0u;
static MBoundingBox gCachedSceneBox;
static unsigned gCachedBoxGeomGen = ~0u;

// Main viewport/render camera restored after ShadowDepthPass overrides the camera
static MCameraOverride gMainCam;
static bool gHasMainCam = false;
static float gMainEyeVector[4] = {0.0f, 0.0f, 10.0f, 1.0f};
static bool gHasMainEye = false;

// Saved render state for clean restore in postDraw
struct SavedState {
    const MBlendState* blend = nullptr;
    const MRasterizerState* raster = nullptr;
    const MDepthStencilState* depth = nullptr;
};
static thread_local std::vector<SavedState> gStateStack;
static const MBlendState* gOpaqueBlend = nullptr;
static const MBlendState* gAlphaBlend = nullptr;
static const MRasterizerState* gShadowRaster = nullptr;
static const MDepthStencilState* gToonDepth = nullptr;
static const MDepthStencilState* gTransparentDepth = nullptr;
static const MDepthStencilState* gShadowDepth = nullptr;
static const MSamplerState* gAnisoSampler = nullptr;

typedef void (*AlphaPhaseFn)(int);
static AlphaPhaseFn resolveAlphaPhase() {
    static const wchar_t* kModules[] = {
        L"reaPencilDraw227.mll",
        L"reaPencilDraw212.mll",
        L"reaPencilDraw206.mll",
        L"reaPencilDraw190.mll",
    };
    for (const wchar_t* modName : kModules) {
        HMODULE mod = GetModuleHandleW(modName);
        if (mod) {
            auto fn = reinterpret_cast<AlphaPhaseFn>(GetProcAddress(mod, "rt_alpha_phase"));
            if (fn) return fn;
        }
    }
    return nullptr;
}

typedef void (*OverridePanelFn)(const char*);
static OverridePanelFn resolveOverridePanel() {
    HMODULE mod = GetModuleHandleW(L"reaPencilDraw227.mll");
    if (!mod) return nullptr;
    return reinterpret_cast<OverridePanelFn>(GetProcAddress(mod, "rt_set_override_panel"));
}

static void releaseTextures() {
    auto renderer = MRenderer::theRenderer();
    auto texMgr = renderer ? renderer->getTextureManager() : nullptr;
    for (auto& slot : gTextures) {
        if (slot.texture && texMgr) {
            texMgr->releaseTexture(slot.texture);
        }
        slot.texture = nullptr;
        slot.uploaded = ~0u;
    }
    gTextures.clear();
}

static void releaseMultiShaderMeshes() {
    for (auto& kv : gMultiShaderMeshes) {
        if (kv.second) kv.second->releaseGl();
    }
    gMultiShaderMeshes.clear();
}

static void releaseToonShaders() {
    auto renderer = MRenderer::theRenderer();
    auto shaderMgr = renderer ? renderer->getShaderManager() : nullptr;
    if (gToonShader && shaderMgr) {
        shaderMgr->releaseShader(gToonShader);
    }
    gToonShader = nullptr;
    if (gMultiFaceShader && shaderMgr) {
        shaderMgr->releaseShader(gMultiFaceShader);
    }
    gMultiFaceShader = nullptr;
    releaseMultiShaderMeshes();
    for (auto* s : gMultiShaders) {
        if (s && shaderMgr) shaderMgr->releaseShader(s);
    }
    gMultiShaders.clear();
    gShaderToBucketIdx.clear();
    gLastBoundBucket = -2;
}

static void releaseShadowResources() {
    auto renderer = MRenderer::theRenderer();
    auto shaderMgr = renderer ? renderer->getShaderManager() : nullptr;
    if (gShadowShader && shaderMgr) {
        shaderMgr->releaseShader(gShadowShader);
    }
    gShadowShader = nullptr;
    gShadowTargets.release();
    gShadowMapValid = false;
    gShadowEverRendered = false;
}

static uint16_t floatToHalf(float f) {
    uint32_t x;
    std::memcpy(&x, &f, sizeof(x));
    uint32_t sign = (x >> 16) & 0x8000u;
    int32_t exp = static_cast<int32_t>((x >> 23) & 0xFFu) - 127 + 15;
    uint32_t mant = x & 0x007FFFFFu;
    if (exp <= 0) {
        if (exp < -10) return static_cast<uint16_t>(sign);
        mant |= 0x00800000u;
        uint32_t shift = static_cast<uint32_t>(14 - exp);
        return static_cast<uint16_t>(sign | (mant >> shift));
    }
    if (exp >= 31) return static_cast<uint16_t>(sign | 0x7C00u);
    return static_cast<uint16_t>(sign | (static_cast<uint32_t>(exp) << 10) | (mant >> 13));
}

static void uploadTextures() {
    auto renderer = MRenderer::theRenderer();
    if (!renderer) return;
    auto texMgr = renderer->getTextureManager();
    if (!texMgr) return;

    for (size_t i = 0; i < gTextures.size(); ++i) {
        auto& slot = gTextures[i];
        if (!slot.width || !slot.height || slot.uploaded == slot.revision) continue;
        if (slot.texture) {
            texMgr->releaseTexture(slot.texture);
            slot.texture = nullptr;
        }
        size_t pixelCount = static_cast<size_t>(slot.width) * slot.height;
        bool generateMips = (slot.height > 1 && slot.width > 1);
        std::string texName = "ReaPencilToonTex_" + std::to_string(i) + "_" + std::to_string(slot.revision);

        MTextureDescription desc;
        desc.setToDefault2DTexture();
        desc.fWidth = slot.width;
        desc.fHeight = slot.height;
        desc.fMipmaps = generateMips ? 0 : 1;

        if (slot.isMaskR8) {
            if (slot.r8.size() < pixelCount) continue;
            desc.fFormat = kR8_UNORM;
            desc.fBytesPerRow = slot.width;
            desc.fBytesPerSlice = slot.width * slot.height;
            slot.texture = texMgr->acquireTexture(texName.c_str(), desc, slot.r8.data(), generateMips);
            std::vector<uint8_t>().swap(slot.r8);
        } else {
            size_t totalFloats = pixelCount * 4;
            if (slot.rgba.size() < totalFloats) continue;
            if (generateMips) {
                // Use 16-bit half-float for 2D textures (50% VRAM, full linear HDR range), parallelized for speed
                std::vector<uint16_t> halfBuf(totalFloats);
                const float* srcPtr = slot.rgba.data();
                uint16_t* dstPtr = halfBuf.data();
                if (totalFloats >= 524288) {
                    unsigned nThreads = std::min<unsigned>(8, std::max<unsigned>(2, std::thread::hardware_concurrency()));
                    size_t chunk = (totalFloats + nThreads - 1) / nThreads;
                    std::vector<std::thread> workers;
                    workers.reserve(nThreads - 1);
                    for (unsigned t = 1; t < nThreads; ++t) {
                        size_t begin = t * chunk;
                        size_t end = std::min(totalFloats, begin + chunk);
                        if (begin < end) {
                            workers.emplace_back([srcPtr, dstPtr, begin, end]() {
                                for (size_t k = begin; k < end; ++k) dstPtr[k] = floatToHalf(srcPtr[k]);
                            });
                        }
                    }
                    size_t end0 = std::min(totalFloats, chunk);
                    for (size_t k = 0; k < end0; ++k) dstPtr[k] = floatToHalf(srcPtr[k]);
                    for (auto& th : workers) th.join();
                } else {
                    for (size_t k = 0; k < totalFloats; ++k) {
                        dstPtr[k] = floatToHalf(srcPtr[k]);
                    }
                }
                desc.fFormat = kR16G16B16A16_FLOAT;
                desc.fBytesPerRow = slot.width * 8;
                desc.fBytesPerSlice = desc.fBytesPerRow * slot.height;
                slot.texture = texMgr->acquireTexture(texName.c_str(), desc, halfBuf.data(), true);
            } else {
                desc.fFormat = kR32G32B32A32_FLOAT;
                desc.fBytesPerRow = slot.width * 16;
                desc.fBytesPerSlice = desc.fBytesPerRow * slot.height;
                slot.texture = texMgr->acquireTexture(texName.c_str(), desc, slot.rgba.data(), false);
            }
            std::vector<float>().swap(slot.rgba);
        }
        if (!slot.texture) {
            gLastError = "Failed to allocate GPU texture: " + texName;
            continue;
        }
        slot.uploaded = slot.revision;
    }
}

static void updateDirectionalLights() {
    gLightCount = 0;
    MStatus status;
    MItDag it(MItDag::kDepthFirst, MFn::kDirectionalLight, &status);
    if (!status) return;

    for (; !it.isDone() && gLightCount < 4; it.next()) {
        MDagPath path;
        if (!it.getPath(path) || !path.isValid() || !path.isVisible()) continue;

        MFnLight fnLight(path, &status);
        if (!status) continue;

        float intensity = fnLight.intensity(&status);
        if (!status) intensity = 1.0f;

        MStatus expStatus;
        MPlug expPlug = fnLight.findPlug("aiExposure", true, &expStatus);
        if (expStatus) {
            intensity *= std::pow(2.0f, expPlug.asFloat());
        }
        if (intensity <= 0.0f) continue;

        MColor col = fnLight.color(&status);
        if (!status) col = MColor(1.0f, 1.0f, 1.0f);

        bool emitDiff = fnLight.lightDiffuse(&status);
        if (!status) emitDiff = true;
        bool emitSpec = fnLight.lightSpecular(&status);
        if (!status) emitSpec = true;
        if (!emitDiff && !emitSpec) continue;

        bool castShd = true;
        MStatus csStatus;
        MPlug csPlug = fnLight.findPlug("aiCastShadows", true, &csStatus);
        if (csStatus) castShd = csPlug.asBool();

        float shdDens = 1.0f;
        MStatus sdStatus;
        MPlug sdPlug = fnLight.findPlug("aiShadowDensity", true, &sdStatus);
        if (sdStatus) shdDens = sdPlug.asFloat();

        MMatrix world = path.inclusiveMatrix(&status);
        if (!status) continue;
        MVector toLight = MVector(0.0, 0.0, 1.0) * world;
        double len = toLight.length();
        if (len > 1e-8) toLight /= len;
        else toLight = MVector(0.0, 1.0, 0.0);

        auto& slot = gLights[gLightCount];
        slot.dirFlags[0] = static_cast<float>(toLight.x);
        slot.dirFlags[1] = static_cast<float>(toLight.y);
        slot.dirFlags[2] = static_cast<float>(toLight.z);
        slot.dirFlags[3] = static_cast<float>((emitDiff ? 1 : 0) | (emitSpec ? 2 : 0));
        slot.castShadows = castShd;
        slot.shadowDensity = shdDens;

        float r = col.r * intensity;
        float g = col.g * intensity;
        float b = col.b * intensity;
        slot.colorLum[0] = r;
        slot.colorLum[1] = g;
        slot.colorLum[2] = b;
        slot.colorLum[3] = std::max(0.0f, 0.2126f * r + 0.7152f * g + 0.0722f * b);
        ++gLightCount;
    }
}

static bool computeSceneShadowBounds(MBoundingBox& outBox) {
    if (gCachedBoxGeomGen == gSceneGeomGeneration && gCachedSceneBox.width() > 0.0) {
        outBox = gCachedSceneBox;
        return true;
    }
    outBox.clear();
    bool any = false;
    MStatus status;
    MItDag it(MItDag::kDepthFirst, MFn::kMesh, &status);
    if (!status) return false;
    for (; !it.isDone(); it.next()) {
        MDagPath path;
        if (!it.getPath(path) || !path.isValid() || !path.isVisible()) continue;
        MFnDagNode fn(path, &status);
        if (!status || fn.isIntermediateObject()) continue;
        MBoundingBox local = fn.boundingBox(&status);
        if (!status) continue;
        MMatrix wm = path.inclusiveMatrix(&status);
        if (!status) continue;
        local.transformUsing(wm);
        outBox.expand(local);
        any = true;
    }
    if (any) {
        gCachedSceneBox = outBox;
        gCachedBoxGeomGen = gSceneGeomGeneration;
    }
    return any;
}

static bool prepareDirectionalShadow(bool& needsShadowPass, bool inInteraction = false) {
    needsShadowPass = false;
    if (!gShadowsEnabled || gLightCount <= 0 || !gLights[0].castShadows || gLights[0].shadowDensity <= 0.0f) {
        return false;
    }

    // Check if shadow map is already up-to-date (same light direction, resolution, and scene geometry)
    float dx = std::abs(gLights[0].dirFlags[0] - gCachedLightDir[0]);
    float dy = std::abs(gLights[0].dirFlags[1] - gCachedLightDir[1]);
    float dz = std::abs(gLights[0].dirFlags[2] - gCachedLightDir[2]);
    bool lightMoved = (dx + dy + dz) > 1e-5f;
    bool resChanged = (gCachedShadowRes != gShadowRes);
    bool geomChanged = (gCachedShadowGeomGen != gSceneGeomGeneration);

    if (gShadowMapValid && gShadowTargets.color && !lightMoved && !resChanged && !geomChanged) {
        gShadowParams[3] = gLights[0].shadowDensity;
        return true; // Reuse cached GPU shadow map -- ZERO shadow pass cost!
    }
    // During active rig/transform drag, reuse the last shadow map until DragRelease (avoids re-rendering 6.95M tris/frame)
    if (inInteraction && gShadowEverRendered && gShadowTargets.color && !lightMoved && !resChanged) {
        gShadowParams[3] = gLights[0].shadowDensity;
        return true;
    }

    MBoundingBox box;
    if (!computeSceneShadowBounds(box)) return false;

    MPoint mn = box.min();
    MPoint mx = box.max();
    MPoint center = box.center();

    MVector Z(gLights[0].dirFlags[0], gLights[0].dirFlags[1], gLights[0].dirFlags[2]);
    if (Z.length() < 1e-6) Z = MVector(0.0, 1.0, 0.0);
    Z.normalize();

    MVector upRef = (std::abs(Z.y) < 0.99) ? MVector(0.0, 1.0, 0.0) : MVector(1.0, 0.0, 0.0);
    MVector X = upRef ^ Z;
    X.normalize();
    MVector Y = Z ^ X;
    Y.normalize();

    double minX = 1e30, maxX = -1e30;
    double minY = 1e30, maxY = -1e30;
    double minZ = 1e30, maxZ = -1e30;

    for (int i = 0; i < 8; ++i) {
        MPoint corner(
            (i & 1) ? mx.x : mn.x,
            (i & 2) ? mx.y : mn.y,
            (i & 4) ? mx.z : mn.z
        );
        MVector rel = corner - center;
        double lx = rel * X;
        double ly = rel * Y;
        double lz = rel * Z;
        minX = std::min(minX, lx); maxX = std::max(maxX, lx);
        minY = std::min(minY, ly); maxY = std::max(maxY, ly);
        minZ = std::min(minZ, lz); maxZ = std::max(maxZ, lz);
    }

    double spanX = std::max(maxX - minX, 0.1);
    double spanY = std::max(maxY - minY, 0.1);
    double spanZ = std::max(maxZ - minZ, 0.1);

    double halfXY = 0.5 * std::max(spanX, spanY) * 1.04;
    double cx = 0.5 * (minX + maxX);
    double cy = 0.5 * (minY + maxY);
    double zMargin = std::max(spanZ * 0.15, halfXY * 0.1);

    MVector eyeVec = MVector(center.x, center.y, center.z) + X * cx + Y * cy + Z * (maxZ + zMargin);
    double nearP = zMargin * 0.5;
    double farP = spanZ + 2.5 * zMargin;

    double v[4][4] = {
        { X.x, Y.x, Z.x, 0.0 },
        { X.y, Y.y, Z.y, 0.0 },
        { X.z, Y.z, Z.z, 0.0 },
        { -(eyeVec * X), -(eyeVec * Y), -(eyeVec * Z), 1.0 }
    };
    gShadowView = MMatrix(v);

    double l = -halfXY, r = halfXY;
    double b = -halfXY, t = halfXY;
    double p[4][4] = {
        { 2.0 / (r - l), 0.0, 0.0, 0.0 },
        { 0.0, 2.0 / (t - b), 0.0, 0.0 },
        { 0.0, 0.0, -2.0 / (farP - nearP), 0.0 },
        { -(r + l) / (r - l), -(t + b) / (t - b), -(farP + nearP) / (farP - nearP), 1.0 }
    };
    gShadowProj = MMatrix(p);
    gShadowViewProj = gShadowView * gShadowProj;

    float orthoWidth = static_cast<float>(2.0 * halfXY);
    gShadowParams[0] = orthoWidth / static_cast<float>(gShadowRes);
    gShadowParams[1] = static_cast<float>(farP - nearP);
    gShadowParams[2] = 1.0f / static_cast<float>(gShadowRes);
    gShadowParams[3] = gLights[0].shadowDensity;

    if (!gShadowTargets.ensure(gShadowRes)) return false;

    gCachedLightDir[0] = gLights[0].dirFlags[0];
    gCachedLightDir[1] = gLights[0].dirFlags[1];
    gCachedLightDir[2] = gLights[0].dirFlags[2];
    gCachedShadowRes = gShadowRes;
    gCachedShadowGeomGen = gSceneGeomGeneration;
    gShadowMapValid = true;
    gShadowEverRendered = true;
    needsShadowPass = true;
    return true;
}

static void bindMaterialUniforms(MShaderInstance* shader, const MaterialParams& p) {
    if (!shader) return;
    shader->setParameter("toonMode", p.toonMode);
    shader->setParameter("baseWeight", p.baseWeight);
    shader->setParameter("baseColor", p.baseColor);
    shader->setParameter("indirectDiffuse", p.indirectDiffuse);

    shader->setParameter("shadowColor", p.shadowColor);
    shader->setParameter("shadowMix", p.shadowMix);
    shader->setParameter("shadowInvert", p.shadowInvert != 0);

    shader->setParameter("specWeight", p.specWeight);
    shader->setParameter("specColor", p.specColor);
    shader->setParameter("specRoughness", p.specRoughness);
    shader->setParameter("specAnisotropy", p.specAnisotropy);
    shader->setParameter("specRotation", p.specRotation);
    shader->setParameter("highlightMix", p.highlightMix);
    shader->setParameter("highlightSource", p.highlightSource);

    shader->setParameter("rimWeight", p.rimWeight);
    shader->setParameter("rimColor", p.rimColor);
    shader->setParameter("rimWidth", p.rimWidth);
    shader->setParameter("rimTint", p.rimTint);

    shader->setParameter("emissionWeight", p.emissionWeight);
    shader->setParameter("emissionColor", p.emissionColor);
    shader->setParameter("clampOutput", p.clampOutput != 0);

    auto bindTex = [&](int texId, const char* texParam, const char* flagParam) {
        bool bound = false;
        if (texId >= 0 && static_cast<size_t>(texId) < gTextures.size() && gTextures[texId].texture) {
            MTextureAssignment assign;
            assign.texture = gTextures[texId].texture;
            bound = static_cast<bool>(shader->setParameter(texParam, assign));
        }
        shader->setParameter(flagParam, bound);
    };

    bindTex(p.baseTexId, "baseTexture", "hasBaseTexture");
    bindTex(p.shadowTexId, "shadowTexture", "hasShadowTexture");
    bindTex(p.baseRampTexId, "baseTonemapTex", "hasBaseTonemap");
    bindTex(p.specRampTexId, "specTonemapTex", "hasSpecTonemap");
    bindTex(p.shadowFacingTexId, "shadowFacingTex", "hasShadowFacing");
    bindTex(p.highlightFacingTexId, "highlightFacingTex", "hasHighlightFacing");
    bindTex(p.highlightTexId, "highlightTexture", "hasHighlightTexture");
    bindTex(p.opacityTexId, "opacityTexture", "hasOpacityTexture");
    bindTex(p.projTexId, "projTexture", "hasProjTexture");
    shader->setParameter("opacitySource", p.opacitySource);
    shader->setParameter("projTarget", p.projTarget);
    if (p.projTexId >= 0) {
        shader->setParameter("projMatrix", p.projMatrix);
    }
}

static void bindAnisoSamplersOnce(MShaderInstance* shader) {
    if (!shader) return;
    if (!gAnisoSampler) {
        MSamplerStateDesc sdesc;
        sdesc.filter = MSamplerState::kAnisotropic;
        sdesc.maxAnisotropy = 8;
        sdesc.addressU = MSamplerState::kTexWrap;
        sdesc.addressV = MSamplerState::kTexWrap;
        gAnisoSampler = MStateManager::acquireSamplerState(sdesc);
    }
    if (gAnisoSampler) {
        shader->setParameter("baseSampler", *gAnisoSampler);
        shader->setParameter("shadowSampler", *gAnisoSampler);
        shader->setParameter("highlightSampler", *gAnisoSampler);
        shader->setParameter("opacitySampler", *gAnisoSampler);
    }
}

static int lookupItemBucket(const MRenderItem* item) {
    if (!item) return -1;
    MDagPath path = item->sourceDagPath();
    MObject comp = item->shadingComponent();
    if (comp.isNull()) comp = item->component();
    if (!path.isValid() && (item->isConsolidated() || item->isMultiDraw())) {
        MGeometryIndexMapping mapping;
        item->sourceIndexMapping(mapping);
        if (mapping.geometryCount() > 0) {
            path = mapping.dagPath(0);
            if (comp.isNull()) comp = mapping.component(0);
        }
    }
    if (!path.isValid()) return -1;
    auto it = gActiveMeshMap.find(dagPathKey(path));
    if (it == gActiveMeshMap.end()) return -1;
    auto& entry = it->second;
    if (entry.fullBucket >= 0) return entry.fullBucket;

    if (comp.isNull()) return -1;
    unsigned hash = MObjectHandle(comp).hashCode();
    auto cached = entry.compCache.find(hash);
    if (cached != entry.compCache.end()) return cached->second;

    int foundBucket = -1;
    MIntArray faces;
    MFnSingleIndexedComponent fnComp(comp);
    if (fnComp.getElements(faces) && faces.length() > 0) {
        int sampleFace = faces[0];
        for (const auto& pb : entry.partialBuckets) {
            if (pb.faces.count(sampleFace)) {
                foundBucket = pb.bucketIdx;
                break;
            }
        }
        if (foundBucket < 0) {
            for (unsigned i = 1; i < faces.length() && foundBucket < 0; ++i) {
                for (const auto& pb : entry.partialBuckets) {
                    if (pb.faces.count(faces[i])) {
                        foundBucket = pb.bucketIdx;
                        break;
                    }
                }
            }
        }
    }
    if (entry.compCache.size() > 4096) entry.compCache.clear();
    entry.compCache[hash] = foundBucket;
    return foundBucket;
}

static void shadowPreDraw(MDrawContext& context, const MRenderItemList&, MShaderInstance* shader) {
    if (!shader) return;
    shader->setParameter("shadowViewProj", gShadowViewProj);
    shader->updateParameters(context);

    auto stateMgr = context.getStateManager();
    if (!stateMgr) return;
    gStateStack.push_back({stateMgr->getBlendState(), stateMgr->getRasterizerState(), stateMgr->getDepthStencilState()});

    if (!gOpaqueBlend) {
        MBlendStateDesc bDesc;
        bDesc.targetBlends[0].blendEnable = false;
        gOpaqueBlend = MStateManager::acquireBlendState(bDesc);
    }
    if (!gShadowRaster) {
        MRasterizerStateDesc rDesc;
        rDesc.cullMode = MRasterizerState::kCullNone;
        gShadowRaster = MStateManager::acquireRasterizerState(rDesc);
    }
    if (!gShadowDepth) {
        MDepthStencilStateDesc dDesc;
        dDesc.depthEnable = true;
        dDesc.depthWriteEnable = true;
        dDesc.depthFunc = MStateManager::kCompareLess;
        gShadowDepth = MStateManager::acquireDepthStencilState(dDesc);
    }
    stateMgr->setBlendState(gOpaqueBlend);
    stateMgr->setRasterizerState(gShadowRaster);
    stateMgr->setDepthStencilState(gShadowDepth);
}

static void shadowPostDraw(MDrawContext& context, const MRenderItemList&, MShaderInstance*) {
    auto stateMgr = context.getStateManager();
    if (!stateMgr || gStateStack.empty()) return;
    SavedState prev = gStateStack.back();
    gStateStack.pop_back();
    stateMgr->setBlendState(prev.blend);
    stateMgr->setRasterizerState(prev.raster);
    stateMgr->setDepthStencilState(prev.depth);
    MStateManager::releaseBlendState(prev.blend);
    MStateManager::releaseRasterizerState(prev.raster);
    MStateManager::releaseDepthStencilState(prev.depth);
}

static void bindFrameUniforms(const MDrawContext& context, MShaderInstance* shader) {
    if (gHasMainEye) {
        shader->setParameter("eyeVector", gMainEyeVector);
    } else {
        MMatrix proj = context.getMatrix(MFrameContext::kProjectionMtx);
        bool ortho = proj(3, 3) > 0.5;
        MDoubleArray eye = context.getTuple(ortho ? MFrameContext::kViewDirection : MFrameContext::kViewPosition);
        if (eye.length() >= 3) {
            float ev[4] = {
                static_cast<float>(ortho ? -eye[0] : eye[0]),
                static_cast<float>(ortho ? -eye[1] : eye[1]),
                static_cast<float>(ortho ? -eye[2] : eye[2]),
                ortho ? 0.0f : 1.0f
            };
            shader->setParameter("eyeVector", ev);
        }
    }

    shader->setParameter("lightCount", gLightCount);
    static const char* kDirNames[4] = {"lightDir0", "lightDir1", "lightDir2", "lightDir3"};
    static const char* kColNames[4] = {"lightColor0", "lightColor1", "lightColor2", "lightColor3"};
    for (int i = 0; i < gLightCount && i < 4; ++i) {
        shader->setParameter(kDirNames[i], gLights[i].dirFlags);
        shader->setParameter(kColNames[i], gLights[i].colorLum);
    }

    bool bindShadow = gShadowReadyThisFrame && gShadowTargets.color != nullptr;
    if (bindShadow) {
        MRenderTargetAssignment rtAssign;
        rtAssign.target = gShadowTargets.color;
        bindShadow = static_cast<bool>(shader->setParameter("shadowMapTex", rtAssign));
        if (bindShadow) {
            shader->setParameter("shadowViewProj", gShadowViewProj);
            shader->setParameter("shadowParams", gShadowParams);
        }
    }
    shader->setParameter("shadowMapEnabled", bindShadow);
}

// Single-pass ToonScenePass preDraw: resolves bucket in O(1) per MRenderItemList
static void toonSinglePreDraw(MDrawContext& context, const MRenderItemList& items, MShaderInstance* shader) {
    if (!shader) return;

    if (gLastFrameLightBound != gFrameCounter) {
        bindFrameUniforms(context, shader);
        gLastFrameLightBound = gFrameCounter;
    }

    int bucketIdx = -1;
    for (int j = 0; j < items.length(); ++j) {
        int b = lookupItemBucket(items.itemAt(j));
        if (b >= 0) {
            if (bucketIdx < 0) bucketIdx = b;
            else if (bucketIdx != b) {
                ++gMixedBatchCount;
            }
        }
    }

    bool allowed = (bucketIdx >= 0 && static_cast<size_t>(bucketIdx) < gActiveBuckets.size());
    if (allowed && gActiveBuckets[bucketIdx]->params.isTransparent != gTransparentPassActive) {
        allowed = false;
    }
    if (allowed && bucketIdx != gLastBoundBucket) {
        bindMaterialUniforms(shader, gActiveBuckets[bucketIdx]->params);
        gLastBoundBucket = bucketIdx;
    }
    shader->setParameter("passAllowed", allowed);
    shader->updateParameters(context);

    auto stateMgr = context.getStateManager();
    if (!stateMgr) return;
    gStateStack.push_back({stateMgr->getBlendState(), stateMgr->getRasterizerState(), stateMgr->getDepthStencilState()});
    if (!gOpaqueBlend) {
        MBlendStateDesc bDesc;
        bDesc.targetBlends[0].blendEnable = false;
        gOpaqueBlend = MStateManager::acquireBlendState(bDesc);
    }
    if (!gAlphaBlend) {
        MBlendStateDesc aDesc;
        aDesc.targetBlends[0].blendEnable = true;
        aDesc.targetBlends[0].sourceBlend = MBlendState::kSourceAlpha;
        aDesc.targetBlends[0].destinationBlend = MBlendState::kInvSourceAlpha;
        aDesc.targetBlends[0].alphaSourceBlend = MBlendState::kOne;
        aDesc.targetBlends[0].alphaDestinationBlend = MBlendState::kInvSourceAlpha;
        gAlphaBlend = MStateManager::acquireBlendState(aDesc);
    }
    if (!gToonDepth) {
        MDepthStencilStateDesc dDesc;
        dDesc.depthEnable = true;
        dDesc.depthWriteEnable = true;
        dDesc.depthFunc = MStateManager::kCompareLessEqual;
        gToonDepth = MStateManager::acquireDepthStencilState(dDesc);
    }
    if (!gTransparentDepth) {
        MDepthStencilStateDesc tdDesc;
        tdDesc.depthEnable = true;
        tdDesc.depthWriteEnable = false;
        tdDesc.depthFunc = MStateManager::kCompareLessEqual;
        gTransparentDepth = MStateManager::acquireDepthStencilState(tdDesc);
    }
    stateMgr->setBlendState(gTransparentPassActive ? gAlphaBlend : gOpaqueBlend);
    stateMgr->setDepthStencilState(gTransparentPassActive ? gTransparentDepth : gToonDepth);
}

// Multi-pass fallback preDraw (used only if force-enabled)
static void toonMultiPreDraw(MDrawContext& context, const MRenderItemList& items, MShaderInstance* shader) {
    if (!shader) return;
    bindFrameUniforms(context, shader);
    bool allowed = true;
    auto it = gShaderToBucketIdx.find(shader);
    if (it != gShaderToBucketIdx.end()) {
        int want = it->second;
        if (want >= 0 && static_cast<size_t>(want) < gActiveBuckets.size() && gActiveBuckets[want]->hasPartialFaces) {
            allowed = false;
            for (int j = 0; j < items.length(); ++j) {
                if (lookupItemBucket(items.itemAt(j)) == want) {
                    allowed = true;
                    break;
                }
            }
        }
    }
    shader->setParameter("passAllowed", allowed);
    shader->updateParameters(context);

    auto stateMgr = context.getStateManager();
    if (!stateMgr) return;
    gStateStack.push_back({stateMgr->getBlendState(), stateMgr->getRasterizerState(), stateMgr->getDepthStencilState()});
    if (!gOpaqueBlend) {
        MBlendStateDesc bDesc;
        bDesc.targetBlends[0].blendEnable = false;
        gOpaqueBlend = MStateManager::acquireBlendState(bDesc);
    }
    if (!gToonDepth) {
        MDepthStencilStateDesc dDesc;
        dDesc.depthEnable = true;
        dDesc.depthWriteEnable = true;
        dDesc.depthFunc = MStateManager::kCompareLessEqual;
        gToonDepth = MStateManager::acquireDepthStencilState(dDesc);
    }
    stateMgr->setBlendState(gOpaqueBlend);
    stateMgr->setDepthStencilState(gToonDepth);
}

static void toonPostDraw(MDrawContext& context, const MRenderItemList&, MShaderInstance*) {
    auto stateMgr = context.getStateManager();
    if (!stateMgr || gStateStack.empty()) return;
    SavedState prev = gStateStack.back();
    gStateStack.pop_back();
    stateMgr->setBlendState(prev.blend);
    stateMgr->setRasterizerState(prev.raster);
    stateMgr->setDepthStencilState(prev.depth);
    MStateManager::releaseBlendState(prev.blend);
    MStateManager::releaseRasterizerState(prev.raster);
    MStateManager::releaseDepthStencilState(prev.depth);
}

static bool syncBucketsToGpu() {
    auto renderer = MRenderer::theRenderer();
    auto shaderMgr = renderer ? renderer->getShaderManager() : nullptr;
    if (!shaderMgr || gShaderPath.empty()) return false;
    MString shaderMPath = utf8ToMString(gShaderPath);

    if (!gShadowShader) {
        gShadowShader = shaderMgr->getEffectsFileShader(
            shaderMPath, "ShadowDepth", nullptr, 0, true, shadowPreDraw, shadowPostDraw);
        if (!gShadowShader) {
            MString err = MShaderManager::getLastError();
            gLastError = std::string("ShadowDepth OGSFX error: ") + err.asChar();
        }
    }

    if (gUploadedRevision == gBucketRevision && (gForceMultiPass ? !gMultiShaders.empty() : gToonShader != nullptr)) {
        return true;
    }
    uploadTextures();

    if (!gToonShader) {
        gToonShader = shaderMgr->getEffectsFileShader(
            shaderMPath, "Main", nullptr, 0, true, toonSinglePreDraw, toonPostDraw);
        if (!gToonShader) {
            MString err = MShaderManager::getLastError();
            MString src = MShaderManager::getLastErrorSource(true, true, 2);
            gLastError = std::string("OGSFX compile error: ") + err.asChar() + "\n" + src.asChar();
            return false;
        }
        gToonShader->setIsTransparent(false);
        bindAnisoSamplersOnce(gToonShader);
    }

    gActiveBuckets.clear();
    gActiveOpaqueToonObjects.clear();
    gActiveTransparentToonObjects.clear();
    gShadowCasterObjects.clear();
    gHasOpaqueToon = false;
    gHasTransparentToon = false;
    gHasMultiShaderOpaque = false;
    gHasMultiShaderTransparent = false;
    for (auto& pending : gPendingBuckets) {
        if (!pending) continue;
        auto active = std::make_unique<ToonBucket>();
        active->name = pending->name;
        active->params = pending->params;
        active->selection = pending->selection;
        active->hasPartialFaces = pending->hasPartialFaces;
        gActiveBuckets.push_back(std::move(active));
    }
    gActiveMeshMap = gPendingMeshMap;
    gActiveToonObjects.clear();
    for (const auto& kv : gActiveMeshMap) {
        const auto& entry = kv.second;
        if (!entry.dagPath.isValid()) continue;
        if (entry.fullBucket >= 0 && static_cast<size_t>(entry.fullBucket) < gActiveBuckets.size()) {
            bool isTrans = gActiveBuckets[entry.fullBucket]->params.isTransparent;
            gActiveToonObjects.add(entry.dagPath, MObject::kNullObj, true);
            if (isTrans) {
                gActiveTransparentToonObjects.add(entry.dagPath, MObject::kNullObj, true);
                gHasTransparentToon = true;
            } else {
                gActiveOpaqueToonObjects.add(entry.dagPath, MObject::kNullObj, true);
                gShadowCasterObjects.add(entry.dagPath, MObject::kNullObj, true);
                gHasOpaqueToon = true;
            }
        } else if (!entry.partialBuckets.empty()) {
            bool anyOpaque = false;
            bool anyTrans = false;
            for (const auto& pb : entry.partialBuckets) {
                if (pb.bucketIdx >= 0 && static_cast<size_t>(pb.bucketIdx) < gActiveBuckets.size()) {
                    if (gActiveBuckets[pb.bucketIdx]->params.isTransparent) anyTrans = true;
                    else anyOpaque = true;
                }
            }
            if (anyOpaque) {
                gHasMultiShaderOpaque = true;
                gShadowCasterObjects.add(entry.dagPath, MObject::kNullObj, true);
            }
            if (anyTrans) {
                gHasMultiShaderTransparent = true;
            }
        }
    }
    if ((gHasMultiShaderOpaque || gHasMultiShaderTransparent) && !gMultiFaceShader) {
        gMultiFaceShader = shaderMgr->getEffectsFileShader(
            shaderMPath, "Main", nullptr, 0, true, nullptr, nullptr);
        if (gMultiFaceShader) {
            gMultiFaceShader->setIsTransparent(false);
            bindAnisoSamplersOnce(gMultiFaceShader);
        }
    }
    // Prune stale GL meshes no longer in gActiveMeshMap
    for (auto it = gMultiShaderMeshes.begin(); it != gMultiShaderMeshes.end(); ) {
        auto activeIt = gActiveMeshMap.find(it->first);
        if (activeIt == gActiveMeshMap.end() || activeIt->second.fullBucket >= 0 || activeIt->second.partialBuckets.empty()) {
            it = gMultiShaderMeshes.erase(it);
        } else {
            ++it;
        }
    }
    if (gHasNonToonObjects) {
        gShadowCasterObjects.merge(gNonToonObjects);
    }
    gLastBoundBucket = -2;

    if (gForceMultiPass) {
        for (auto* s : gMultiShaders) {
            if (s) shaderMgr->releaseShader(s);
        }
        gMultiShaders.clear();
        gShaderToBucketIdx.clear();
        for (size_t i = 0; i < gActiveBuckets.size(); ++i) {
            MShaderInstance* inst = shaderMgr->getEffectsFileShader(
                shaderMPath, "Main", nullptr, 0, true, toonMultiPreDraw, toonPostDraw);
            if (!inst) return false;
            inst->setIsTransparent(false);
            bindAnisoSamplersOnce(inst);
            bindMaterialUniforms(inst, gActiveBuckets[i]->params);
            gShaderToBucketIdx[inst] = static_cast<int>(i);
            gMultiShaders.push_back(inst);
        }
    }

    gUploadedRevision = gBucketRevision;
    return true;
}

// --- MSceneRender Operations ---

class ShadowDepthPass : public MSceneRender {
public:
    MCameraOverride lightCam;
    ShadowDepthPass() : MSceneRender("ReaPencil_toon_shadow") {}

    void preRender() override { ++gShadowRenders; }
    const MCameraOverride* cameraOverride() override { return &lightCam; }
    MRenderTarget* const* targetOverrideList(unsigned& count) override {
        count = 2;
        return gShadowTargets.list;
    }
    MSceneFilterOption renderFilterOverride() override { return kRenderShadedItems; }
    const MSelectionList* objectSetOverride() override {
        return gHasTransparentToon ? &gShadowCasterObjects : nullptr;
    }
    MUint64 getObjectTypeExclusions() override {
        return kExcludeNurbsCurves | kExcludeLocators | kExcludeJoints | kExcludeCameras | kExcludeLights;
    }
    const MShaderInstance* shaderOverride() override { return gShadowShader; }
    MClearOperation& clearOperation() override {
        float white[4] = {1.0f, 1.0f, 1.0f, 1.0f};
        mClearOperation.setMask(MClearOperation::kClearAll);
        mClearOperation.setClearColor(white);
        mClearOperation.setClearGradient(false);
        mClearOperation.setOverridesColors(true);
        mClearOperation.setClearDepth(1.0f);
        return mClearOperation;
    }
};

class StandardScenePass : public MSceneRender {
public:
    bool shadedOnly = false;
    explicit StandardScenePass(const MString& name, bool shaded = false)
        : MSceneRender(name), shadedOnly(shaded) {}
    MSceneFilterOption renderFilterOverride() override {
        return shadedOnly ? kRenderShadedItems : kRenderAllItems;
    }
    MClearOperation& clearOperation() override { return mClearOperation; }
};

class BaseNonToonPass : public MSceneRender {
public:
    BaseNonToonPass() : MSceneRender("ReaPencil_toon_base") {}
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }
    MSceneFilterOption renderFilterOverride() override { return kRenderShadedItems; }
    const MSelectionList* objectSetOverride() override { return &gNonToonObjects; }
    MUint64 getObjectTypeExclusions() override {
        return gHasNonToonObjects
            ? (kExcludeNurbsCurves | kExcludeLocators | kExcludeJoints | kExcludeCameras | kExcludeLights)
            : kExcludeAll;
    }
    MClearOperation& clearOperation() override { return mClearOperation; }
};

// Single consolidated pass for ALL opaque aiToon meshes!
class ToonSinglePass : public MSceneRender {
public:
    ToonSinglePass() : MSceneRender("ReaPencil_toon_surface") {}
    void preRender() override {
        gTransparentPassActive = false;
        gLastBoundBucket = -2;
        gLastFrameLightBound = ~0u;
    }
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }
    MSceneFilterOption renderFilterOverride() override { return kRenderShadedItems; }
    const MSelectionList* objectSetOverride() override {
        return gHasTransparentToon ? &gActiveOpaqueToonObjects : &gActiveToonObjects;
    }
    MUint64 getObjectTypeExclusions() override {
        return gHasOpaqueToon
            ? (kExcludeNurbsCurves | kExcludeLocators | kExcludeJoints | kExcludeCameras | kExcludeLights)
            : kExcludeAll;
    }
    const MShaderInstance* shaderOverride() override { return gToonShader; }
    MClearOperation& clearOperation() override {
        mClearOperation.setMask(MClearOperation::kClearNone);
        return mClearOperation;
    }
};

// Lightweight pass for alpha-cutout & translucent aiToon decals/glass (only active when needed)
class ToonTransparentPass : public MSceneRender {
public:
    ToonTransparentPass() : MSceneRender("ReaPencil_toon_transparent") {}
    void preRender() override {
        gTransparentPassActive = true;
        gLastBoundBucket = -2;
        gLastFrameLightBound = ~0u;
    }
    void postRender() override {
        gTransparentPassActive = false;
    }
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }
    MSceneFilterOption renderFilterOverride() override { return kRenderShadedItems; }
    const MSelectionList* objectSetOverride() override { return &gActiveTransparentToonObjects; }
    MUint64 getObjectTypeExclusions() override {
        return gHasTransparentToon
            ? (kExcludeNurbsCurves | kExcludeLocators | kExcludeJoints | kExcludeCameras | kExcludeLights)
            : kExcludeAll;
    }
    const MShaderInstance* shaderOverride() override { return gToonShader; }
    MClearOperation& clearOperation() override {
        mClearOperation.setMask(MClearOperation::kClearNone);
        return mClearOperation;
    }
};

class ToonMultiPass : public MSceneRender {
public:
    size_t bucketIndex = 0;
    explicit ToonMultiPass(const MString& name) : MSceneRender(name) {}
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }
    MSceneFilterOption renderFilterOverride() override { return kRenderShadedItems; }
    const MSelectionList* objectSetOverride() override {
        return bucketIndex < gActiveBuckets.size() ? &gActiveBuckets[bucketIndex]->selection : nullptr;
    }
    MUint64 getObjectTypeExclusions() override {
        return kExcludeNurbsCurves | kExcludeLocators | kExcludeJoints | kExcludeCameras | kExcludeLights;
    }
    const MShaderInstance* shaderOverride() override {
        return bucketIndex < gMultiShaders.size() ? gMultiShaders[bucketIndex] : nullptr;
    }
    MClearOperation& clearOperation() override {
        mClearOperation.setMask(MClearOperation::kClearNone);
        return mClearOperation;
    }
};

static bool isPathInIsolateList(const MDagPath& path, const MSelectionList& isoList) {
    MDagPath cur = path;
    while (cur.length() > 0) {
        if (isoList.hasItem(cur)) return true;
        if (!cur.pop()) break;
    }
    return false;
}

static bool resolveToonAttribLocations(GLuint prog, GLint& locPos, GLint& locNorm, GLint& locUv) {
    locPos = gGl.getAttribLocation(prog, "inPosition");
    locNorm = gGl.getAttribLocation(prog, "inNormal");
    locUv = gGl.getAttribLocation(prog, "inUV");
    if (locPos >= 0 && locNorm >= 0 && locUv >= 0) return true;

    GLint count = 0;
    gGl.getProgramiv(prog, GL_ACTIVE_ATTRIBUTES, &count);
    for (GLint i = 0; i < count; ++i) {
        GLcharRP nameBuf[256] = {};
        GLsizei len = 0;
        GLint size = 0;
        GLenum type = 0;
        gGl.getActiveAttrib(prog, static_cast<GLuint>(i), 255, &len, &size, &type, nameBuf);
        std::string lower(nameBuf, len);
        for (char& ch : lower) ch = static_cast<char>(std::tolower(static_cast<unsigned char>(ch)));
        GLint loc = gGl.getAttribLocation(prog, nameBuf);
        if (loc < 0) continue;
        if (locPos < 0 && (lower.find("position") != std::string::npos || lower.find("pos") != std::string::npos)) {
            locPos = loc;
        } else if (locNorm < 0 && (lower.find("normal") != std::string::npos || lower.find("norm") != std::string::npos)) {
            locNorm = loc;
        } else if (locUv < 0 && (lower.find("uv") != std::string::npos || lower.find("texcoord") != std::string::npos)) {
            locUv = loc;
        }
    }
    return locPos >= 0;
}

static bool extractMultiShaderCpu(
    const MeshMaterialLookup& entry,
    std::vector<float>& outPos,
    std::vector<float>& outNorm,
    std::vector<float>& outUv,
    unsigned& outVertCount,
    bool& outHasNorm,
    bool& outHasUv,
    std::vector<std::pair<int, std::vector<uint32_t>>>& outBucketIndices
) {
    outPos.clear();
    outNorm.clear();
    outUv.clear();
    outBucketIndices.clear();
    outVertCount = 0;
    outHasNorm = false;
    outHasUv = false;
    if (!entry.dagPath.isValid() || entry.partialBuckets.empty()) return false;

    MGeometryRequirements req;
    MVertexBufferDescriptor posDesc("", MGeometry::kPosition, MGeometry::kFloat, 3);
    MVertexBufferDescriptor normDesc("", MGeometry::kNormal, MGeometry::kFloat, 3);
    MVertexBufferDescriptor uvDesc("", MGeometry::kTexture, MGeometry::kFloat, 2);
    req.addVertexRequirement(posDesc);
    req.addVertexRequirement(normDesc);
    req.addVertexRequirement(uvDesc);

    std::vector<MIndexBufferDescriptor> idxDescs;
    std::vector<int> descBuckets;
    idxDescs.reserve(entry.partialBuckets.size());
    descBuckets.reserve(entry.partialBuckets.size());
    for (size_t k = 0; k < entry.partialBuckets.size(); ++k) {
        const auto& pb = entry.partialBuckets[k];
        if (pb.comp.isNull() || pb.bucketIdx < 0) continue;
        MString idxName = MString("rp_multi_idx_") + static_cast<int>(k);
        MIndexBufferDescriptor desc(
            MIndexBufferDescriptor::kTriangle,
            idxName,
            MGeometry::kTriangles,
            0,
            pb.comp,
            MGeometry::kUnsignedInt32
        );
        req.addIndexingRequirement(desc);
        idxDescs.push_back(desc);
        descBuckets.push_back(pb.bucketIdx);
    }
    if (idxDescs.empty()) return false;

    MStatus st;
    MGeometryExtractor extractor(req, entry.dagPath, MHWRender::kPolyGeom_Normal, &st);
    if (!st) return false;

    unsigned vCount = extractor.vertexCount();
    if (vCount == 0) return false;

    outPos.resize(static_cast<size_t>(vCount) * 3, 0.0f);
    if (!extractor.populateVertexBuffer(outPos.data(), vCount, posDesc)) return false;

    outNorm.resize(static_cast<size_t>(vCount) * 3, 0.0f);
    outHasNorm = static_cast<bool>(extractor.populateVertexBuffer(outNorm.data(), vCount, normDesc));

    outUv.resize(static_cast<size_t>(vCount) * 2, 0.0f);
    outHasUv = static_cast<bool>(extractor.populateVertexBuffer(outUv.data(), vCount, uvDesc));

    for (size_t k = 0; k < idxDescs.size(); ++k) {
        unsigned primCount = extractor.primitiveCount(idxDescs[k]);
        if (primCount == 0) continue;
        unsigned minCount = MGeometryExtractor::minimumBufferSize(primCount, MGeometry::kTriangles);
        if (minCount == 0) continue;
        std::vector<uint32_t> indices(minCount, 0u);
        if (extractor.populateIndexBuffer(indices.data(), primCount, idxDescs[k])) {
            outBucketIndices.emplace_back(descBuckets[k], std::move(indices));
        }
    }
    outVertCount = vCount;
    return !outBucketIndices.empty();
}

static bool ensureMultiShaderGpuMesh(unsigned long long key, const MeshMaterialLookup& entry, MultiShaderGpuMesh*& outMesh) {
    outMesh = nullptr;
    if (!entry.dagPath.isValid()) return false;

    MStatus st;
    MFnDagNode fnDag(entry.dagPath, &st);
    if (!st) return false;
    MBoundingBox box = fnDag.boundingBox(&st);
    MPoint bMin = st ? box.min() : MPoint();
    MPoint bMax = st ? box.max() : MPoint();

    int smoothMode = 0;
    int smoothLevel = 0;
    MFnDependencyNode fnDep(entry.dagPath.node());
    MPlug smPlug = fnDep.findPlug("displaySmoothMesh", false, &st);
    if (st) smoothMode = smPlug.asInt();
    MPlug slPlug = fnDep.findPlug("smoothLevel", false, &st);
    if (st) smoothLevel = slPlug.asInt();

    auto& ptr = gMultiShaderMeshes[key];
    if (!ptr) ptr = std::make_unique<MultiShaderGpuMesh>();
    MultiShaderGpuMesh& gpu = *ptr;

    bool bboxChanged = (gpu.bboxMin.distanceTo(bMin) > 1e-5 || gpu.bboxMax.distanceTo(bMax) > 1e-5);
    bool needsRebuild = (
        gpu.vao == 0 ||
        gpu.bucketRev != gBucketRevision ||
        gpu.geomGen != gSceneGeomGeneration ||
        gpu.smoothMode != smoothMode ||
        gpu.smoothLevel != smoothLevel ||
        bboxChanged ||
        gInInteractionThisFrame
    );

    if (needsRebuild) {
        std::vector<float> posData, normData, uvData;
        unsigned vCount = 0;
        bool hasNorm = false, hasUv = false;
        std::vector<std::pair<int, std::vector<uint32_t>>> bucketIndices;
        if (!extractMultiShaderCpu(entry, posData, normData, uvData, vCount, hasNorm, hasUv, bucketIndices)) {
            return false;
        }
        gpu.releaseGl();
        gGl.genVertexArrays(1, &gpu.vao);
        gGl.genBuffers(1, &gpu.vboPos);
        gGl.bindBuffer(GL_ARRAY_BUFFER, gpu.vboPos);
        gGl.bufferData(GL_ARRAY_BUFFER, static_cast<GLsizeiptrRP>(posData.size() * sizeof(float)), posData.data(), GL_DYNAMIC_DRAW);

        if (hasNorm) {
            gGl.genBuffers(1, &gpu.vboNorm);
            gGl.bindBuffer(GL_ARRAY_BUFFER, gpu.vboNorm);
            gGl.bufferData(GL_ARRAY_BUFFER, static_cast<GLsizeiptrRP>(normData.size() * sizeof(float)), normData.data(), GL_DYNAMIC_DRAW);
        }
        if (hasUv) {
            gGl.genBuffers(1, &gpu.vboUv);
            gGl.bindBuffer(GL_ARRAY_BUFFER, gpu.vboUv);
            gGl.bufferData(GL_ARRAY_BUFFER, static_cast<GLsizeiptrRP>(uvData.size() * sizeof(float)), uvData.data(), GL_DYNAMIC_DRAW);
        }
        for (const auto& bi : bucketIndices) {
            int bIdx = bi.first;
            if (bIdx < 0 || static_cast<size_t>(bIdx) >= gActiveBuckets.size()) continue;
            MultiShaderSubDraw sub;
            sub.bucketIdx = bIdx;
            sub.indexCount = static_cast<unsigned>(bi.second.size());
            sub.isTransparent = gActiveBuckets[bIdx]->params.isTransparent;
            gGl.genBuffers(1, &sub.ebo);
            gGl.bindBuffer(GL_ELEMENT_ARRAY_BUFFER, sub.ebo);
            gGl.bufferData(GL_ELEMENT_ARRAY_BUFFER, static_cast<GLsizeiptrRP>(bi.second.size() * sizeof(uint32_t)), bi.second.data(), GL_STATIC_DRAW);
            gpu.draws.push_back(sub);
        }
        gpu.dagPath = entry.dagPath;
        gpu.bucketRev = gBucketRevision;
        gpu.geomGen = gSceneGeomGeneration;
        gpu.smoothMode = smoothMode;
        gpu.smoothLevel = smoothLevel;
        gpu.vertexCount = vCount;
        gpu.hasNormal = hasNorm;
        gpu.hasUv = hasUv;
        gpu.bboxMin = bMin;
        gpu.bboxMax = bMax;
        gpu.boundProg = -1;
    }

    outMesh = &gpu;
    return !gpu.draws.empty();
}

class MultiShaderToonPass : public MUserRenderOperation {
    bool transparentPass = false;
public:
    MultiShaderToonPass(const MString& name, bool transparent)
        : MUserRenderOperation(name), transparentPass(transparent) {}

    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }
    bool requiresResetDeviceStates() const override { return true; }

    MStatus execute(const MDrawContext& context) override {
        if (!gMultiFaceShader || !gGl.ensure()) return MS::kSuccess;
        if (context.getSelectionInfo()) return MS::kSuccess;

        unsigned int style = context.getDisplayStyle();
        bool isShaded = (style & (MFrameContext::kGouraudShaded | MFrameContext::kFlatShaded | MFrameContext::kTextured)) != 0;
        if (!isShaded) return MS::kSuccess;
        if (context.objectTypeExclusions() & MFrameContext::kExcludeMeshes) return MS::kSuccess;

        bool hasIsoFilter = false;
        MSelectionList isoList;
        MString dest;
        if (context.renderingDestination(dest) == MFrameContext::k3dViewport && dest.length() > 0) {
            M3dView view;
            if (M3dView::getM3dViewFromModelPanel(dest, view) && view.viewIsFiltered()) {
                if (view.filteredObjectList(isoList)) {
                    hasIsoFilter = true;
                }
            }
        }

        MStatus st;
        MMatrix viewProj = context.getMatrix(MFrameContext::kViewProjMtx, &st);
        if (!st) return MS::kSuccess;

        GLint prevVao = 0, prevArr = 0, prevElem = 0;
        glGetIntegerv(GL_VERTEX_ARRAY_BINDING, &prevVao);
        glGetIntegerv(GL_ARRAY_BUFFER_BINDING, &prevArr);
        glGetIntegerv(GL_ELEMENT_ARRAY_BUFFER_BINDING, &prevElem);

        auto stateMgr = context.getStateManager();
        const MBlendState* prevBlend = stateMgr ? stateMgr->getBlendState() : nullptr;
        const MRasterizerState* prevRaster = stateMgr ? stateMgr->getRasterizerState() : nullptr;
        const MDepthStencilState* prevDepth = stateMgr ? stateMgr->getDepthStencilState() : nullptr;

        if (!gOpaqueBlend) {
            MBlendStateDesc bDesc;
            bDesc.targetBlends[0].blendEnable = false;
            gOpaqueBlend = MStateManager::acquireBlendState(bDesc);
        }
        if (!gAlphaBlend) {
            MBlendStateDesc aDesc;
            aDesc.targetBlends[0].blendEnable = true;
            aDesc.targetBlends[0].sourceBlend = MBlendState::kSourceAlpha;
            aDesc.targetBlends[0].destinationBlend = MBlendState::kInvSourceAlpha;
            aDesc.targetBlends[0].alphaSourceBlend = MBlendState::kOne;
            aDesc.targetBlends[0].alphaDestinationBlend = MBlendState::kInvSourceAlpha;
            gAlphaBlend = MStateManager::acquireBlendState(aDesc);
        }
        if (!gToonDepth) {
            MDepthStencilStateDesc dDesc;
            dDesc.depthEnable = true;
            dDesc.depthWriteEnable = true;
            dDesc.depthFunc = MStateManager::kCompareLessEqual;
            gToonDepth = MStateManager::acquireDepthStencilState(dDesc);
        }
        if (!gTransparentDepth) {
            MDepthStencilStateDesc tdDesc;
            tdDesc.depthEnable = true;
            tdDesc.depthWriteEnable = false;
            tdDesc.depthFunc = MStateManager::kCompareLessEqual;
            gTransparentDepth = MStateManager::acquireDepthStencilState(tdDesc);
        }
        if (!gShadowRaster) {
            MRasterizerStateDesc rDesc;
            rDesc.cullMode = MRasterizerState::kCullNone;
            gShadowRaster = MStateManager::acquireRasterizerState(rDesc);
        }
        if (stateMgr) {
            stateMgr->setBlendState(transparentPass ? gAlphaBlend : gOpaqueBlend);
            stateMgr->setRasterizerState(gShadowRaster);
            stateMgr->setDepthStencilState(transparentPass ? gTransparentDepth : gToonDepth);
        }

        bindFrameUniforms(context, gMultiFaceShader);
        gMultiFaceShader->setParameter("useManualXf", true);
        gMultiFaceShader->setParameter("passAllowed", true);

        for (const auto& kv : gActiveMeshMap) {
            const auto& entry = kv.second;
            if (entry.fullBucket >= 0 || entry.partialBuckets.empty()) continue;
            if (!entry.dagPath.isValid() || !entry.dagPath.isVisible()) continue;
            if (hasIsoFilter && !isPathInIsolateList(entry.dagPath, isoList)) continue;

            MultiShaderGpuMesh* gpu = nullptr;
            if (!ensureMultiShaderGpuMesh(kv.first, entry, gpu) || !gpu) continue;

            MMatrix worldMtx = entry.dagPath.inclusiveMatrix(&st);
            if (!st) continue;
            MMatrix worldIT = worldMtx.inverse().transpose();
            MMatrix wvp = worldMtx * viewProj;

            gMultiFaceShader->setParameter("manualWorldXf", worldMtx);
            gMultiFaceShader->setParameter("manualWorldITXf", worldIT);
            gMultiFaceShader->setParameter("manualWvpXf", wvp);

            for (const auto& sub : gpu->draws) {
                if (sub.isTransparent != transparentPass || sub.indexCount == 0 || !sub.ebo) continue;
                if (sub.bucketIdx < 0 || static_cast<size_t>(sub.bucketIdx) >= gActiveBuckets.size()) continue;

                bindMaterialUniforms(gMultiFaceShader, gActiveBuckets[sub.bucketIdx]->params);
                if (!gMultiFaceShader->bind(context)) continue;
                gMultiFaceShader->updateParameters(context);
                if (gMultiFaceShader->activatePass(context, 0)) {
                    GLint curProg = 0;
                    glGetIntegerv(GL_CURRENT_PROGRAM, &curProg);
                    if (curProg > 0) {
                        if (gpu->boundProg != curProg) {
                            GLint lp = -1, ln = -1, lu = -1;
                            if (resolveToonAttribLocations(static_cast<GLuint>(curProg), lp, ln, lu)) {
                                gGl.bindVertexArray(gpu->vao);
                                gGl.bindBuffer(GL_ARRAY_BUFFER, gpu->vboPos);
                                gGl.enableVertexAttribArray(static_cast<GLuint>(lp));
                                gGl.vertexAttribPointer(static_cast<GLuint>(lp), 3, GL_FLOAT, GL_FALSE, 0, nullptr);
                                if (ln >= 0) {
                                    if (gpu->hasNormal && gpu->vboNorm) {
                                        gGl.bindBuffer(GL_ARRAY_BUFFER, gpu->vboNorm);
                                        gGl.enableVertexAttribArray(static_cast<GLuint>(ln));
                                        gGl.vertexAttribPointer(static_cast<GLuint>(ln), 3, GL_FLOAT, GL_FALSE, 0, nullptr);
                                    } else {
                                        gGl.disableVertexAttribArray(static_cast<GLuint>(ln));
                                        gGl.vertexAttrib3f(static_cast<GLuint>(ln), 0.0f, 1.0f, 0.0f);
                                    }
                                }
                                if (lu >= 0) {
                                    if (gpu->hasUv && gpu->vboUv) {
                                        gGl.bindBuffer(GL_ARRAY_BUFFER, gpu->vboUv);
                                        gGl.enableVertexAttribArray(static_cast<GLuint>(lu));
                                        gGl.vertexAttribPointer(static_cast<GLuint>(lu), 2, GL_FLOAT, GL_FALSE, 0, nullptr);
                                    } else {
                                        gGl.disableVertexAttribArray(static_cast<GLuint>(lu));
                                        gGl.vertexAttrib2f(static_cast<GLuint>(lu), 0.0f, 0.0f);
                                    }
                                }
                                gpu->boundProg = curProg;
                                gpu->boundLocPos = lp;
                                gpu->boundLocNorm = ln;
                                gpu->boundLocUv = lu;
                            }
                        }
                        if (gpu->boundProg == curProg && gpu->boundLocPos >= 0) {
                            gGl.bindVertexArray(gpu->vao);
                            gGl.bindBuffer(GL_ELEMENT_ARRAY_BUFFER, sub.ebo);
                            glDrawElements(GL_TRIANGLES, static_cast<GLsizei>(sub.indexCount), GL_UNSIGNED_INT, nullptr);
                        }
                    }
                }
                gMultiFaceShader->unbind(context);
            }
        }

        gGl.bindVertexArray(static_cast<GLuint>(prevVao));
        gGl.bindBuffer(GL_ARRAY_BUFFER, static_cast<GLuint>(prevArr));
        gGl.bindBuffer(GL_ELEMENT_ARRAY_BUFFER, static_cast<GLuint>(prevElem));

        if (stateMgr) {
            if (prevBlend) { stateMgr->setBlendState(prevBlend); MStateManager::releaseBlendState(prevBlend); }
            if (prevRaster) { stateMgr->setRasterizerState(prevRaster); MStateManager::releaseRasterizerState(prevRaster); }
            if (prevDepth) { stateMgr->setDepthStencilState(prevDepth); MStateManager::releaseDepthStencilState(prevDepth); }
        }
        return MS::kSuccess;
    }
};

class AlphaDepthPass : public MSceneRender {
    MSelectionList helperSel;
public:
    AlphaDepthPass() : MSceneRender("ReaPencil_alpha_depth") {}
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }
    void preRender() override {
        helperSel.clear();
        MItDag it(MItDag::kDepthFirst);
        for (; !it.isDone(); it.next()) {
            MFnDependencyNode fn(it.currentItem());
            if (fn.typeName() == "reaToonViewport") {
                MDagPath path;
                if (it.getPath(path)) helperSel.add(path);
            }
        }
        if (auto fn = resolveAlphaPhase()) fn(1);
    }
    void postRender() override {
        if (auto fn = resolveAlphaPhase()) fn(0);
    }
    const MSelectionList* objectSetOverride() override { return &helperSel; }
    MSceneFilterOption renderFilterOverride() override { return kRenderNonShadedItems; }
    MClearOperation& clearOperation() override {
        mClearOperation.setMask(MClearOperation::kClearNone);
        return mClearOperation;
    }
};

class OverlayPass : public MSceneRender {
public:
    OverlayPass() : MSceneRender("ReaPencil_toon_overlay") {}
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }
    void preRender() override {
        if (auto fn = resolveAlphaPhase()) fn(0);
    }
    MSceneFilterOption renderFilterOverride() override { return kRenderNonShadedItems; }
    MClearOperation& clearOperation() override {
        mClearOperation.setMask(MClearOperation::kClearNone);
        return mClearOperation;
    }
};

class PreviewToonOverride : public MRenderOverride {
    ShadowDepthPass shadowPass;
    StandardScenePass stdScene{"ReaPencil_scene", false};
    StandardScenePass alphaSurface{"ReaPencil_alpha_surface", true};
    BaseNonToonPass toonBase;
    ToonSinglePass toonSingle;
    MultiShaderToonPass multiShaderOpaque{"ReaPencil_toon_multi_opaque", false};
    ToonTransparentPass toonTransparent;
    MultiShaderToonPass multiShaderTransparent{"ReaPencil_toon_multi_transparent", true};
    std::vector<std::unique_ptr<ToonMultiPass>> toonMultiPasses;
    AlphaDepthPass alphaDepth;
    OverlayPass overlay;
    MHUDRender hud;
    MPresentTarget present{"ReaPencil_present"};

    std::vector<MRenderOperation*> ops;
    size_t cursor = 0;

    void applyBackgroundClear(MSceneRender& pass) {
        auto& clear = pass.clearOperation();
        clear.setMask(MClearOperation::kClearAll);
        auto ctx = getFrameContext();
        if (!ctx) return;
        MFrameContext::BackgroundParams bg;
        ctx->getBackgroundParameters(bg);
        float c1[4] = {bg.clearColor1.r, bg.clearColor1.g, bg.clearColor1.b, bg.clearColor1.a};
        float c2[4] = {bg.clearColor2.r, bg.clearColor2.g, bg.clearColor2.b, bg.clearColor2.a};
        clear.setClearColor(c1);
        clear.setClearColor2(c2);
        clear.setClearGradient(bg.displayGradient);
        clear.setOverridesColors(true);
    }

public:
    PreviewToonOverride() : MRenderOverride(kOverrideName) {}
    ~PreviewToonOverride() override = default;

    DrawAPI supportedDrawAPIs() const override { return kOpenGLCoreProfile; }
    MString uiName() const override { return kOverrideUiName; }

    bool startOperationIterator() override {
        cursor = 0;
        return !ops.empty();
    }
    MRenderOperation* renderOperation() override {
        return cursor < ops.size() ? ops[cursor] : nullptr;
    }
    bool nextRenderOperation() override {
        ++cursor;
        return cursor < ops.size();
    }

    MStatus cleanup() override {
        if (auto fn = resolveOverridePanel()) fn("");
        return MS::kSuccess;
    }

    MStatus setup(const MString& destination) override {
        ++gFrameCounter;
        if (auto fn = resolveOverridePanel()) fn(destination.asChar());

        // Zero-Python fast path on clean interactive frames!
        if (gPythonNeedsSetup) {
            MString pyCmd = MString("import reatoon.toon_viewport as _tv; _tv.on_setup('") + destination + "')";
            MGlobal::executePythonCommand(pyCmd, false, false);
        }

        ops.clear();
        gShadowReadyThisFrame = false;
        gHasMainCam = false;
        gHasMainEye = false;
        bool inInteraction = false;
        bool inSelection = false;
        if (auto ctx = getFrameContext()) {
            inInteraction = ctx->inUserInteraction();
            inSelection = (ctx->getSelectionInfo() != nullptr);
            MDagPath camPath = ctx->getCurrentCameraPath();
            if (camPath.isValid()) {
                gMainCam = MCameraOverride();
                gMainCam.mCameraPath = camPath;
                gHasMainCam = true;

                MStatus camStatus;
                MFnCamera fnCam(camPath, &camStatus);
                MMatrix camWorld = camPath.inclusiveMatrix(&camStatus);
                if (camStatus) {
                    bool isOrtho = fnCam.isOrtho(&camStatus);
                    if (camStatus && isOrtho) {
                        // Maya camera looks along local -Z, so local +Z points toward the orthographic camera
                        MVector toCam(camWorld(2, 0), camWorld(2, 1), camWorld(2, 2));
                        double len = toCam.length();
                        if (len > 1e-8) toCam /= len;
                        else toCam = MVector(0.0, 0.0, 1.0);
                        gMainEyeVector[0] = static_cast<float>(toCam.x);
                        gMainEyeVector[1] = static_cast<float>(toCam.y);
                        gMainEyeVector[2] = static_cast<float>(toCam.z);
                        gMainEyeVector[3] = 0.0f;
                    } else {
                        gMainEyeVector[0] = static_cast<float>(camWorld(3, 0));
                        gMainEyeVector[1] = static_cast<float>(camWorld(3, 1));
                        gMainEyeVector[2] = static_cast<float>(camWorld(3, 2));
                        gMainEyeVector[3] = 1.0f;
                    }
                    gHasMainEye = true;
                }
            }
        }

        gInInteractionThisFrame = inInteraction;
        if (inSelection) {
            applyBackgroundClear(stdScene);
            ops.push_back(&stdScene);
            ops.push_back(&hud);
            ops.push_back(&present);
            return MS::kSuccess;
        }

        bool useToon = gToonEnabled && !gShaderPath.empty() && !gPendingBuckets.empty();
        if (useToon) {
            updateDirectionalLights();
            useToon = syncBucketsToGpu() && !gActiveBuckets.empty();
        }

        if (useToon) {
            bool needsShadowPass = false;
            if (gShadowShader && prepareDirectionalShadow(needsShadowPass, inInteraction)) {
                gShadowReadyThisFrame = true;
                if (needsShadowPass) {
                    shadowPass.lightCam.mUseViewMatrix = true;
                    shadowPass.lightCam.mViewMatrix = gShadowView;
                    shadowPass.lightCam.mUseProjectionMatrix = true;
                    shadowPass.lightCam.mProjectionMatrix = gShadowProj;
                    ops.push_back(&shadowPass);
                }
            }

            applyBackgroundClear(toonBase);
            ops.push_back(&toonBase);

            if (!gForceMultiPass) {
                if (gHasOpaqueToon) {
                    ops.push_back(&toonSingle);
                }
                if (gHasMultiShaderOpaque) {
                    ops.push_back(&multiShaderOpaque);
                }
                if (gHasTransparentToon) {
                    ops.push_back(&toonTransparent);
                }
                if (gHasMultiShaderTransparent) {
                    ops.push_back(&multiShaderTransparent);
                }
            } else {
                while (toonMultiPasses.size() < gActiveBuckets.size()) {
                    MString pname = MString("ReaPencil_toon_mat_") + static_cast<int>(toonMultiPasses.size());
                    toonMultiPasses.push_back(std::make_unique<ToonMultiPass>(pname));
                }
                for (size_t i = 0; i < gActiveBuckets.size(); ++i) {
                    toonMultiPasses[i]->bucketIndex = i;
                    ops.push_back(toonMultiPasses[i].get());
                }
            }

            if (gAlphaMode) ops.push_back(&alphaDepth);
            ops.push_back(&overlay);
            ops.push_back(&hud);
            ops.push_back(&present);
        } else if (gAlphaMode) {
            applyBackgroundClear(alphaSurface);
            ops.push_back(&alphaSurface);
            ops.push_back(&alphaDepth);
            ops.push_back(&overlay);
            ops.push_back(&hud);
            ops.push_back(&present);
        } else {
            applyBackgroundClear(stdScene);
            ops.push_back(&stdScene);
            ops.push_back(&hud);
            ops.push_back(&present);
        }

        return MS::kSuccess;
    }
};

static PreviewToonOverride* gOverride = nullptr;

} // namespace

// --- C ABI Exports for Python ctypes ---

extern "C" __declspec(dllexport) void rp_toon_set_shader(const char* path) {
    std::string next = path ? path : "";
    if (gShaderPath != next) {
        gShaderPath = next;
        releaseToonShaders();
        releaseShadowResources();
        ++gBucketRevision;
    }
}

extern "C" __declspec(dllexport) void rp_toon_set_enabled(int enabled) {
    gToonEnabled = (enabled != 0);
}

extern "C" __declspec(dllexport) int rp_toon_get_enabled() {
    return gToonEnabled ? 1 : 0;
}

extern "C" __declspec(dllexport) void rp_toon_set_shadows_enabled(int enabled) {
    gShadowsEnabled = (enabled != 0);
    if (gShadowsEnabled) gShadowMapValid = false;
}

extern "C" __declspec(dllexport) int rp_toon_get_shadows_enabled() {
    return gShadowsEnabled ? 1 : 0;
}

extern "C" __declspec(dllexport) void rp_toon_set_shadow_res(unsigned res) {
    if (res >= 512 && res <= 4096 && gShadowRes != res) {
        gShadowRes = res;
        gShadowMapValid = false;
    }
}

extern "C" __declspec(dllexport) void rp_toon_set_python_dirty(int dirty) {
    gPythonNeedsSetup = (dirty != 0);
}

extern "C" __declspec(dllexport) void rp_toon_invalidate_shadows() {
    ++gSceneGeomGeneration;
    gShadowMapValid = false;
}

extern "C" __declspec(dllexport) void rp_toon_set_multipass(int enabled) {
    bool next = (enabled != 0);
    if (gForceMultiPass != next) {
        gForceMultiPass = next;
        ++gBucketRevision;
    }
}

extern "C" __declspec(dllexport) void rp_toon_set_alpha_mode(int enabled) {
    gAlphaMode = (enabled != 0);
}

extern "C" __declspec(dllexport) unsigned rp_toon_frames() {
    return gFrameCounter;
}

extern "C" __declspec(dllexport) unsigned rp_toon_shadow_renders() {
    return gShadowRenders;
}

extern "C" __declspec(dllexport) unsigned rp_toon_mixed_batches() {
    return gMixedBatchCount;
}

extern "C" __declspec(dllexport) unsigned rp_toon_bucket_count() {
    return static_cast<unsigned>(gPendingBuckets.size());
}

extern "C" __declspec(dllexport) int rp_toon_light_count() {
    updateDirectionalLights();
    return gLightCount;
}

extern "C" __declspec(dllexport) int rp_toon_get_light(int idx, float* dirFlagsOut, float* colorLumOut) {
    if (idx < 0 || idx >= gLightCount || !dirFlagsOut || !colorLumOut) return 0;
    std::memcpy(dirFlagsOut, gLights[idx].dirFlags, 4 * sizeof(float));
    std::memcpy(colorLumOut, gLights[idx].colorLum, 4 * sizeof(float));
    return 1;
}

extern "C" __declspec(dllexport) const char* rp_toon_last_error() {
    return gLastError.c_str();
}

extern "C" __declspec(dllexport) void rp_toon_set_texture(unsigned id, const float* rgba, unsigned w, unsigned h, unsigned rev) {
    if (id >= 512 || !rgba || !w || !h || w > 4096 || h > 4096) return;
    if (gTextures.size() <= id) gTextures.resize(static_cast<size_t>(id) + 1);
    auto& slot = gTextures[id];
    if (!slot.isMaskR8 && slot.revision == rev && slot.width == w && slot.height == h && slot.uploaded == rev) return;
    slot.isMaskR8 = false;
    std::vector<uint8_t>().swap(slot.r8);
    slot.width = w;
    slot.height = h;
    slot.revision = rev;
    slot.rgba.assign(rgba, rgba + static_cast<size_t>(w) * h * 4);
}

extern "C" __declspec(dllexport) void rp_toon_set_texture_r8(unsigned id, const uint8_t* r8, unsigned w, unsigned h, unsigned rev) {
    if (id >= 512 || !r8 || !w || !h || w > 4096 || h > 4096) return;
    if (gTextures.size() <= id) gTextures.resize(static_cast<size_t>(id) + 1);
    auto& slot = gTextures[id];
    if (slot.isMaskR8 && slot.revision == rev && slot.width == w && slot.height == h && slot.uploaded == rev) return;
    slot.isMaskR8 = true;
    std::vector<float>().swap(slot.rgba);
    slot.width = w;
    slot.height = h;
    slot.revision = rev;
    slot.r8.assign(r8, r8 + static_cast<size_t>(w) * h);
}

extern "C" __declspec(dllexport) void rp_toon_release_gpu() {
    releaseToonShaders();
    releaseShadowResources();
    releaseTextures();
    gActiveBuckets.clear();
    gPendingBuckets.clear();
    gActiveMeshMap.clear();
    gPendingMeshMap.clear();
    gActiveToonObjects.clear();
    gActiveOpaqueToonObjects.clear();
    gActiveTransparentToonObjects.clear();
    gShadowCasterObjects.clear();
    gPendingToonObjects.clear();
    gNonToonObjects.clear();
    gHasOpaqueToon = false;
    gHasTransparentToon = false;
    gHasMultiShaderOpaque = false;
    gHasMultiShaderTransparent = false;
    gHasNonToonObjects = false;
    gUploadedRevision = ~0u;
    gPythonNeedsSetup = true;
}

extern "C" __declspec(dllexport) void rp_toon_begin() {
    gPendingBuckets.clear();
    gPendingMeshMap.clear();
    gPendingToonObjects.clear();
    gNonToonObjects.clear();
    gHasNonToonObjects = false;
    gLastError.clear();
}

extern "C" __declspec(dllexport) void rp_toon_set_non_toon(const char* newlinePaths) {
    gNonToonObjects.clear();
    gHasNonToonObjects = false;
    if (!newlinePaths || !newlinePaths[0]) return;
    std::istringstream stream(newlinePaths);
    std::string row;
    while (std::getline(stream, row)) {
        if (!row.empty()) {
            if (gNonToonObjects.add(utf8ToMString(row))) {
                gHasNonToonObjects = true;
            }
        }
    }
}

extern "C" __declspec(dllexport) int rp_toon_add_bucket(
    const char* name,
    int toonMode,
    float baseWeight, const float* baseColor, float indirectDiffuse,
    const float* shadowColor, float shadowMix, int shadowInvert,
    float specWeight, const float* specColor, float specRoughness, float highlightMix,
    float rimWeight, const float* rimColor, float rimWidth, float rimTint,
    float emissionWeight, const float* emissionColor, int clampOutput,
    int baseTexId, int shadowTexId, int baseRampTexId, int specRampTexId,
    const char* newlineTargets) {
    if (!newlineTargets || !newlineTargets[0]) return 0;

    int bucketIdx = static_cast<int>(gPendingBuckets.size());
    auto bucket = std::make_unique<ToonBucket>();
    bucket->name = name ? name : "";
    auto& p = bucket->params;
    p.toonMode = toonMode;
    p.baseWeight = baseWeight;
    if (baseColor) { p.baseColor[0] = baseColor[0]; p.baseColor[1] = baseColor[1]; p.baseColor[2] = baseColor[2]; }
    p.indirectDiffuse = indirectDiffuse;

    if (shadowColor) { p.shadowColor[0] = shadowColor[0]; p.shadowColor[1] = shadowColor[1]; p.shadowColor[2] = shadowColor[2]; }
    p.shadowMix = shadowMix;
    p.shadowInvert = shadowInvert;

    p.specWeight = specWeight;
    if (specColor) { p.specColor[0] = specColor[0]; p.specColor[1] = specColor[1]; p.specColor[2] = specColor[2]; }
    p.specRoughness = specRoughness;
    p.highlightMix = highlightMix;

    p.rimWeight = rimWeight;
    if (rimColor) { p.rimColor[0] = rimColor[0]; p.rimColor[1] = rimColor[1]; p.rimColor[2] = rimColor[2]; }
    p.rimWidth = rimWidth;
    p.rimTint = rimTint;

    p.emissionWeight = emissionWeight;
    if (emissionColor) { p.emissionColor[0] = emissionColor[0]; p.emissionColor[1] = emissionColor[1]; p.emissionColor[2] = emissionColor[2]; }
    p.clampOutput = clampOutput;

    p.baseTexId = baseTexId;
    p.shadowTexId = shadowTexId;
    p.baseRampTexId = baseRampTexId;
    p.specRampTexId = specRampTexId;

    MSelectionList rawSel;
    std::istringstream stream(newlineTargets);
    std::string row;
    while (std::getline(stream, row)) {
        if (!row.empty()) rawSel.add(utf8ToMString(row));
    }
    if (rawSel.length() == 0) return 0;

    for (unsigned i = 0; i < rawSel.length(); ++i) {
        MDagPath path;
        MObject comp;
        if (!rawSel.getDagPath(i, path, comp) || !path.isValid()) continue;
        bucket->selection.add(path, MObject::kNullObj, true);
        gPendingToonObjects.add(path, MObject::kNullObj, true);

        auto& entry = gPendingMeshMap[dagPathKey(path)];
        entry.dagPath = path;
        if (comp.isNull()) {
            entry.fullBucket = bucketIdx;
        } else {
            bucket->hasPartialFaces = true;
            entry.fullBucket = -1;
            MeshMaterialLookup::FaceRangeBucket* target = nullptr;
            for (auto& pb : entry.partialBuckets) {
                if (pb.bucketIdx == bucketIdx) { target = &pb; break; }
            }
            if (!target) {
                entry.partialBuckets.push_back({bucketIdx, MObject::kNullObj, {}});
                target = &entry.partialBuckets.back();
            }
            MIntArray ids;
            MFnSingleIndexedComponent fnComp(comp);
            if (fnComp.getElements(ids)) {
                for (unsigned j = 0; j < ids.length(); ++j) {
                    target->faces.insert(ids[j]);
                }
            }
            if (target->comp.isNull()) {
                target->comp = comp;
            } else if (ids.length() > 0) {
                MFnSingleIndexedComponent dstComp(target->comp);
                dstComp.addElements(ids);
            }
        }
    }

    if (bucket->selection.length() == 0) return 0;
    gPendingBuckets.push_back(std::move(bucket));
    return 1;
}

extern "C" __declspec(dllexport) void rp_toon_set_last_bucket_extra(
    int shadowFacingTexId,
    int highlightFacingTexId,
    int highlightSource
) {
    if (gPendingBuckets.empty() || !gPendingBuckets.back()) return;
    auto& p = gPendingBuckets.back()->params;
    p.shadowFacingTexId = shadowFacingTexId;
    p.highlightFacingTexId = highlightFacingTexId;
    p.highlightSource = highlightSource;
}

extern "C" __declspec(dllexport) void rp_toon_set_last_bucket_v2(
    int highlightTexId,
    int opacityTexId,
    int opacitySource,
    int projTexId,
    int projTarget,
    const double* projMatrix16
) {
    if (gPendingBuckets.empty() || !gPendingBuckets.back()) return;
    auto& p = gPendingBuckets.back()->params;
    p.highlightTexId = highlightTexId;
    p.opacityTexId = opacityTexId;
    p.opacitySource = opacitySource;
    p.projTexId = projTexId;
    p.projTarget = projTarget;
    p.isTransparent = (opacitySource != 0);
    if (projMatrix16) {
        double m[4][4];
        for (int r = 0; r < 4; ++r) {
            for (int c = 0; c < 4; ++c) {
                m[r][c] = projMatrix16[r * 4 + c];
            }
        }
        p.projMatrix = MMatrix(m);
    } else {
        p.projMatrix.setToIdentity();
    }
}

extern "C" __declspec(dllexport) void rp_toon_set_last_bucket_spec_aniso(
    float specAnisotropy,
    float specRotation
) {
    if (gPendingBuckets.empty() || !gPendingBuckets.back()) return;
    auto& p = gPendingBuckets.back()->params;
    p.specAnisotropy = specAnisotropy;
    p.specRotation = specRotation;
}

extern "C" __declspec(dllexport) void rp_toon_end() {
    ++gBucketRevision;
    ++gSceneGeomGeneration;
    gShadowMapValid = false;
    gMixedBatchCount = 0;
}

extern "C" __declspec(dllexport) unsigned rp_toon_multi_mesh_count() {
    unsigned n = 0;
    for (const auto& kv : gPendingMeshMap) {
        if (kv.second.fullBucket < 0 && !kv.second.partialBuckets.empty()) ++n;
    }
    return n;
}

extern "C" __declspec(dllexport) int rp_toon_test_multi_extract(int* outVerts, int* outSubDraws, int* outTotalIndices) {
    int totalV = 0, totalSubs = 0, totalIdx = 0;
    for (const auto& kv : gPendingMeshMap) {
        const auto& entry = kv.second;
        if (entry.fullBucket >= 0 || entry.partialBuckets.empty()) continue;
        std::vector<float> pos, norm, uv;
        unsigned vCount = 0;
        bool hn = false, hu = false;
        std::vector<std::pair<int, std::vector<uint32_t>>> bi;
        if (!extractMultiShaderCpu(entry, pos, norm, uv, vCount, hn, hu, bi)) {
            return 0;
        }
        totalV += static_cast<int>(vCount);
        totalSubs += static_cast<int>(bi.size());
        for (const auto& item : bi) totalIdx += static_cast<int>(item.second.size());
    }
    if (outVerts) *outVerts = totalV;
    if (outSubDraws) *outSubDraws = totalSubs;
    if (outTotalIndices) *outTotalIndices = totalIdx;
    return 1;
}

extern "C" __declspec(dllexport) int rp_toon_verify_shader(const char* path) {
    auto renderer = MRenderer::theRenderer();
    if (!renderer) return -1;
    auto mgr = renderer->getShaderManager();
    if (!mgr) return -2;
    MString mpath = utf8ToMString(path ? path : "");
    MShaderInstance* mainInst = mgr->getEffectsFileShader(mpath, "Main", nullptr, 0, false);
    if (!mainInst) {
        MString err = MShaderManager::getLastError();
        MString src = MShaderManager::getLastErrorSource(true, true, 2);
        gLastError = std::string("Main: ") + err.asChar() + "\n" + src.asChar();
        return 0;
    }
    mgr->releaseShader(mainInst);

    MShaderInstance* shdInst = mgr->getEffectsFileShader(mpath, "ShadowDepth", nullptr, 0, false);
    if (!shdInst) {
        MString err = MShaderManager::getLastError();
        MString src = MShaderManager::getLastErrorSource(true, true, 2);
        gLastError = std::string("ShadowDepth: ") + err.asChar() + "\n" + src.asChar();
        return -3;
    }
    mgr->releaseShader(shdInst);
    gLastError.clear();
    return 1;
}

MStatus initializePlugin(MObject object) {
    MFnPlugin plugin(object, "ReaPencil independent project", "0.8.82", "Any");
    auto renderer = MRenderer::theRenderer();
    if (!renderer) return MS::kFailure;
    if (!gOverride) {
        gOverride = new PreviewToonOverride();
        MStatus status = renderer->registerOverride(gOverride);
        if (!status) {
            delete gOverride;
            gOverride = nullptr;
            return status;
        }
    }
    return MS::kSuccess;
}

MStatus uninitializePlugin(MObject) {
    auto renderer = MRenderer::theRenderer();
    if (renderer && gOverride) {
        renderer->deregisterOverride(gOverride);
    }
    delete gOverride;
    gOverride = nullptr;

    releaseToonShaders();
    gActiveBuckets.clear();
    gPendingBuckets.clear();
    gActiveMeshMap.clear();
    gPendingMeshMap.clear();
    gActiveToonObjects.clear();
    gActiveOpaqueToonObjects.clear();
    gActiveTransparentToonObjects.clear();
    gShadowCasterObjects.clear();
    gHasOpaqueToon = false;
    gHasTransparentToon = false;
    gPendingToonObjects.clear();
    gNonToonObjects.clear();
    gHasNonToonObjects = false;
    releaseShadowResources();
    releaseTextures();

    if (gOpaqueBlend) { MStateManager::releaseBlendState(gOpaqueBlend); gOpaqueBlend = nullptr; }
    if (gAlphaBlend) { MStateManager::releaseBlendState(gAlphaBlend); gAlphaBlend = nullptr; }
    if (gShadowRaster) { MStateManager::releaseRasterizerState(gShadowRaster); gShadowRaster = nullptr; }
    if (gToonDepth) { MStateManager::releaseDepthStencilState(gToonDepth); gToonDepth = nullptr; }
    if (gTransparentDepth) { MStateManager::releaseDepthStencilState(gTransparentDepth); gTransparentDepth = nullptr; }
    if (gShadowDepth) { MStateManager::releaseDepthStencilState(gShadowDepth); gShadowDepth = nullptr; }
    if (gAnisoSampler) { MStateManager::releaseSamplerState(gAnisoSampler); gAnisoSampler = nullptr; }

    return MS::kSuccess;
}
