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
#include <atomic>
#include <cctype>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <functional>
#include <immintrin.h>
#include <intrin.h>
#include <memory>
#include <mutex>
#include <sstream>
#include <string>
#include <thread>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include <maya/M3dView.h>
#include <maya/MAnimControl.h>
#include <maya/MBoundingBox.h>
#include <maya/MDagPath.h>
#include <maya/MDagPathArray.h>
#include <maya/MDrawContext.h>
#include <maya/MEventMessage.h>
#include <maya/MTime.h>
#include <maya/MFnAreaLight.h>
#include <maya/MFnCamera.h>
#include <maya/MFnDagNode.h>
#include <maya/MFnDependencyNode.h>
#include <maya/MFnInstancer.h>
#include <maya/MFnLight.h>
#include <maya/MFnMesh.h>
#include <maya/MFnNurbsCurve.h>
#include <maya/MFnNonExtendedLight.h>
#include <maya/MFnPlugin.h>
#include <maya/MFnSet.h>
#include <maya/MLightLinks.h>
#include <maya/MFnComponentListData.h>
#include <maya/MFnSingleIndexedComponent.h>
#include <maya/MFnSpotLight.h>
#include <maya/MFloatArray.h>
#include <maya/MFloatPoint.h>
#include <maya/MFloatPointArray.h>
#include <maya/MFloatVectorArray.h>
#include <maya/MFrameContext.h>
#include <maya/MGeometryExtractor.h>
#include <maya/MGlobal.h>
#include <maya/MHWGeometry.h>
#include <maya/MIntArray.h>
#include <maya/MItDag.h>
#include <maya/MItDependencyGraph.h>
#include <maya/MItDependencyNodes.h>
#include <maya/MItMeshPolygon.h>
#include <maya/MMatrix.h>
#include <maya/MMatrixArray.h>
#include <maya/MObjectHandle.h>
#include <maya/MPlug.h>
#include <maya/MPlugArray.h>
#include <maya/MPoint.h>
#include <maya/MPointArray.h>
#include <maya/MRenderTargetManager.h>
#include <maya/MSelectionList.h>
#include <maya/MShaderManager.h>
#include <maya/MStateManager.h>
#include <maya/MStringArray.h>
#include <maya/MTextureManager.h>
#include <maya/MUiMessage.h>
#include <maya/MVector.h>
#include <maya/MViewport2Renderer.h>

#include "rtx_engine.h"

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
    int toonMode = 0;           // 0 = direct aiToon, 1 = layered aiMatte/aiLayerRgba, 2 = aiStandardSurface PBR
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

    // aiStandardSurface PBR fields (toonMode == 2)
    float pbrDiffuseRoughness = 0.0f;
    float pbrMetalness = 0.0f;
    float pbrSpecIOR = 1.5f;
    float pbrSubsurface = 0.0f;
    float pbrCoatWeight = 0.0f;
    float pbrCoatRoughness = 0.1f;
    float pbrCoatIOR = 1.5f;
    float pbrCoatColor[4] = {1.0f, 1.0f, 1.0f, 1.0f};
    float pbrSheenWeight = 0.0f;
    float pbrSheenRoughness = 0.3f;
    float pbrSheenColor[4] = {1.0f, 1.0f, 1.0f, 1.0f};
    float pbrScalarOpacity = 1.0f;
    bool pbrAlphaCutout = false;
    int normalTexId = -1;
    float normalStrength = 1.0f;
    int pbrMapsTexId = -1;
    int rtxBaseUvSet = 0;
    int rtxDetailTexId = -1;
    int rtxDetailUvSet = 0;
    int rtxDetailBlendMode = 1;
    float rtxDetailAlpha = 1.0f;
    // PBR Transmission & Random-Walk Subsurface Scattering parameters
    float pbrTransmission = 0.0f;
    float pbrTransColor[3] = {1.0f, 1.0f, 1.0f};
    float pbrTransDepth = 0.0f;
    float pbrTransScatter[3] = {0.0f, 0.0f, 0.0f};
    float pbrTransScatterAniso = 0.0f;
    float pbrTransExtraRough = 0.0f;
    int pbrTransTexId = -1;
    float pbrSssRadius[3] = {1.0f, 1.0f, 1.0f};
    float pbrSssScale = 1.0f;
    float pbrSssAniso = 0.0f;
    int pbrSssType = 1;
    bool pbrThinWalled = false;
    bool pbrIsVolume = false;
    float pbrThinFilmThickness = 0.0f;
    float pbrThinFilmIOR = 1.5f;
    float pbrTransDispersion = 0.0f;
    int pbrCoatTexId = -1;
    int pbrTransProjLocalIdx = -1;
    std::vector<reatoon_rtx::RtxWorldProjLayer> rtxProjLayers;
    // Real-time 3D Geometric Displacement (Scalar / Vector VDM, UDIM-aware)
    int dispTexId = -1;
    float dispScale = 0.0f;
    int dispMode = 0; // 0=none, 1=scalar normal, 2=object VDM, 3=tangent VDM, 4=world VDM
};

struct TextureSlot {
    std::vector<float> rgba;
    std::vector<uint8_t> r8;
    std::vector<uint16_t> rtxRgba16f; // retained linear FP16 RGBA copy for DXR/VP2 upload (2x smaller, 4x less copy!)
    std::vector<uint8_t> rtxRgba8;    // retained 8-bit RGBA copy for R8 masks
    bool isMaskR8 = false;
    unsigned width = 0;
    unsigned height = 0;
    unsigned revision = 0;
    unsigned uploaded = ~0u;
    MTexture* texture = nullptr;
};

static inline bool hasF16cVp() {
    static const bool supported = []() {
        int regs[4] = {};
        __cpuid(regs, 1);
        return (regs[2] & (1 << 29)) != 0;
    }();
    return supported;
}

static inline float halfToFloatScalarVp(uint16_t h) {
    const uint32_t sign = (static_cast<uint32_t>(h & 0x8000u)) << 16u;
    const uint32_t exp = (h >> 10u) & 0x1Fu;
    const uint32_t mant = h & 0x03FFu;
    if (exp == 0u) {
        if (mant == 0u) return 0.0f;
        float val = std::ldexp(static_cast<float>(mant), -24);
        return sign ? -val : val;
    }
    if (exp == 31u) return 0.0f;
    uint32_t fbits = sign | ((exp + 112u) << 23u) | (mant << 13u);
    float out = 0.0f;
    std::memcpy(&out, &fbits, sizeof(float));
    return out;
}

static inline void unpackOctNormalVp(uint32_t oct, float& nx, float& ny, float& nz) {
    const int16_t ix = static_cast<int16_t>(oct & 0xFFFFu);
    const int16_t iy = static_cast<int16_t>((oct >> 16u) & 0xFFFFu);
    float x = std::clamp(static_cast<float>(ix) * (1.0f / 32767.0f), -1.0f, 1.0f);
    float y = std::clamp(static_cast<float>(iy) * (1.0f / 32767.0f), -1.0f, 1.0f);
    float z = 1.0f - std::fabs(x) - std::fabs(y);
    if (z < 0.0f) {
        const float ox = x, oy = y;
        x = (1.0f - std::fabs(oy)) * (ox >= 0.0f ? 1.0f : -1.0f);
        y = (1.0f - std::fabs(ox)) * (oy >= 0.0f ? 1.0f : -1.0f);
    }
    float len = std::sqrt(x * x + y * y + z * z);
    if (len > 1e-8f) {
        float inv = 1.0f / len;
        nx = x * inv; ny = y * inv; nz = z * inv;
    } else {
        nx = 0.0f; ny = 1.0f; nz = 0.0f;
    }
}

static inline uint16_t floatToHalfScalarVp(float f) {
    if (f > 65000.0f) f = 65000.0f;
    else if (f < -65000.0f) f = -65000.0f;
    uint32_t x;
    std::memcpy(&x, &f, sizeof(x));
    uint32_t sign = (x >> 16) & 0x8000u;
    int32_t exp = static_cast<int32_t>((x >> 23) & 0xFFu) - 127 + 15;
    uint32_t mant = x & 0x007FFFFFu;
    if (exp <= 0) {
        if (exp < -10) return static_cast<uint16_t>(sign);
        mant |= 0x00800000u;
        return static_cast<uint16_t>(sign | (mant >> static_cast<uint32_t>(14 - exp)));
    }
    if (exp >= 31) return static_cast<uint16_t>(sign | 0x7C00u);
    return static_cast<uint16_t>(sign | (static_cast<uint32_t>(exp) << 10) | (mant >> 13));
}

static inline void convertFloatToHalfVp(const float* src, uint16_t* dst, size_t count) {
    size_t k = 0;
    if (hasF16cVp()) {
        const __m128 vMin = _mm_set1_ps(-65000.0f);
        const __m128 vMax = _mm_set1_ps(65000.0f);
        for (; k + 4 <= count; k += 4) {
            __m128 v = _mm_loadu_ps(src + k);
            v = _mm_min_ps(_mm_max_ps(v, vMin), vMax);
            __m128i h = _mm_cvtps_ph(v, _MM_FROUND_TO_NEAREST_INT);
            _mm_storel_epi64(reinterpret_cast<__m128i*>(dst + k), h);
        }
    }
    for (; k < count; ++k) dst[k] = floatToHalfScalarVp(src[k]);
}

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
    // Pre-resolved plugs for ultra-fast per-frame visHash (avoids 300+ string findPlug calls/frame)
    MPlug plugPv;
    MPlug plugCs;
    MPlug plugDispSmooth;
    MPlug plugSmoothLvl;
    int lastSmoothSig = 0;
    struct AncestorOvrPlugs {
        MPlug en;
        MPlug vis;
        MPlug shading;
        MPlug dispType;
    };
    std::vector<AncestorOvrPlugs> ancestorOvrPlugs;
    bool hasAnimVis = false;
    bool cachedVis = true;
    bool cachedPv = true;
    bool cachedCs = true;
    bool visPlugsCached = false;
    bool isRtxBoundDyn = false;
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
#ifndef GL_RGBA16F
#define GL_RGBA16F 0x881A
#define GL_RGB32F 0x8815
#define GL_RG16F 0x822F
#define GL_RG 0x8227
#define GL_R32F 0x822E
#define GL_HALF_FLOAT 0x140B
#define GL_RED 0x1903
#define GL_TEXTURE0 0x84C0
#define GL_TEXTURE1 0x84C1
#define GL_TEXTURE2 0x84C2
#define GL_ACTIVE_TEXTURE 0x84E0
#define GL_VERTEX_SHADER 0x8B31
#define GL_FRAGMENT_SHADER 0x8B30
#define GL_COMPILE_STATUS 0x8B81
#define GL_LINK_STATUS 0x8B82
#define GL_CLAMP_TO_EDGE 0x812F
#endif
#ifndef GL_BLEND_SRC_RGB
#define GL_BLEND_DST_RGB 0x80C8
#define GL_BLEND_SRC_RGB 0x80C9
#define GL_BLEND_DST_ALPHA 0x80CA
#define GL_BLEND_SRC_ALPHA 0x80CB
#endif
#ifndef GL_FRAMEBUFFER
#define GL_FRAMEBUFFER 0x8D40
#define GL_READ_FRAMEBUFFER 0x8CA8
#define GL_DRAW_FRAMEBUFFER 0x8CA9
#define GL_READ_FRAMEBUFFER_BINDING 0x8CAA
#define GL_DRAW_FRAMEBUFFER_BINDING 0x8CA6
#define GL_COLOR_ATTACHMENT0 0x8CE0
#define GL_COLOR_ATTACHMENT1 0x8CE1
#define GL_DEPTH_ATTACHMENT 0x8D00
#define GL_DEPTH_STENCIL_ATTACHMENT 0x821A
#define GL_DEPTH_STENCIL 0x84F9
#define GL_UNSIGNED_INT_24_8 0x84FA
#define GL_DEPTH24_STENCIL8 0x88F0
#define GL_DEPTH32F_STENCIL8 0x8CAD
#define GL_FLOAT_32_UNSIGNED_INT_24_8_REV 0x8DAD
#define GL_DEPTH_COMPONENT24 0x81A6
#define GL_DEPTH_COMPONENT32F 0x8CAC
#define GL_RENDERBUFFER 0x8D41
#define GL_RENDERBUFFER_BINDING 0x8CA7
#define GL_RENDERBUFFER_INTERNAL_FORMAT 0x8D44
#define GL_FRAMEBUFFER_ATTACHMENT_OBJECT_TYPE 0x8CD0
#define GL_FRAMEBUFFER_ATTACHMENT_OBJECT_NAME 0x8CD1
#define GL_FRAMEBUFFER_COMPLETE 0x8CD5
#define GL_TEXTURE_2D_MULTISAMPLE 0x9100
#define GL_TEXTURE_BINDING_2D_MULTISAMPLE 0x9104
#define GL_FRAMEBUFFER_SRGB 0x8DB9
#define GL_SAMPLE_BUFFERS 0x80A8
#endif
#ifndef GL_DEDICATED_MEMORY_OBJECT_EXT
#define GL_DEDICATED_MEMORY_OBJECT_EXT 0x9581
#endif
#ifndef GL_HANDLE_TYPE_D3D12_RESOURCE_EXT
#define GL_HANDLE_TYPE_D3D12_RESOURCE_EXT 0x958A
#endif
#ifndef GL_HANDLE_TYPE_D3D12_FENCE_EXT
#define GL_HANDLE_TYPE_D3D12_FENCE_EXT 0x9594
#endif
#ifndef GL_D3D12_FENCE_VALUE_EXT
#define GL_D3D12_FENCE_VALUE_EXT 0x9595
#endif
#ifndef GL_LAYOUT_GENERAL_EXT
#define GL_LAYOUT_GENERAL_EXT 0x958D
#endif
#ifndef GL_LAYOUT_SHADER_READ_ONLY_EXT
#define GL_LAYOUT_SHADER_READ_ONLY_EXT 0x958F
#endif
typedef ptrdiff_t GLsizeiptrRP;
typedef char GLcharRP;
typedef uint64_t GLuint64RP;

struct GlApi {
    void (APIENTRY* genVertexArrays)(GLsizei, GLuint*) = nullptr;
    void (APIENTRY* deleteVertexArrays)(GLsizei, const GLuint*) = nullptr;
    void (APIENTRY* bindVertexArray)(GLuint) = nullptr;
    void (APIENTRY* genBuffers)(GLsizei, GLuint*) = nullptr;
    void (APIENTRY* deleteBuffers)(GLsizei, const GLuint*) = nullptr;
    void (APIENTRY* bindBuffer)(GLenum, GLuint) = nullptr;
    void (APIENTRY* bufferData)(GLenum, GLsizeiptrRP, const void*, GLenum) = nullptr;
    void (APIENTRY* bufferSubData)(GLenum, GLsizeiptrRP, GLsizeiptrRP, const void*) = nullptr;
    void (APIENTRY* enableVertexAttribArray)(GLuint) = nullptr;
    void (APIENTRY* disableVertexAttribArray)(GLuint) = nullptr;
    void (APIENTRY* vertexAttribPointer)(GLuint, GLint, GLenum, GLboolean, GLsizei, const void*) = nullptr;
    void (APIENTRY* vertexAttrib2f)(GLuint, GLfloat, GLfloat) = nullptr;
    void (APIENTRY* vertexAttrib3f)(GLuint, GLfloat, GLfloat, GLfloat) = nullptr;
    void (APIENTRY* getProgramiv)(GLuint, GLenum, GLint*) = nullptr;
    void (APIENTRY* getActiveAttrib)(GLuint, GLuint, GLsizei, GLsizei*, GLint*, GLenum*, GLcharRP*) = nullptr;
    GLint (APIENTRY* getAttribLocation)(GLuint, const GLcharRP*) = nullptr;
    GLuint (APIENTRY* createShader)(GLenum) = nullptr;
    void (APIENTRY* shaderSource)(GLuint, GLsizei, const GLcharRP* const*, const GLint*) = nullptr;
    void (APIENTRY* compileShader)(GLuint) = nullptr;
    void (APIENTRY* getShaderiv)(GLuint, GLenum, GLint*) = nullptr;
    void (APIENTRY* getShaderInfoLog)(GLuint, GLsizei, GLsizei*, GLcharRP*) = nullptr;
    GLuint (APIENTRY* createProgram)() = nullptr;
    void (APIENTRY* attachShader)(GLuint, GLuint) = nullptr;
    void (APIENTRY* linkProgram)(GLuint) = nullptr;
    void (APIENTRY* getProgramInfoLog)(GLuint, GLsizei, GLsizei*, GLcharRP*) = nullptr;
    void (APIENTRY* deleteShader)(GLuint) = nullptr;
    void (APIENTRY* deleteProgram)(GLuint) = nullptr;
    void (APIENTRY* useProgram)(GLuint) = nullptr;
    GLint (APIENTRY* getUniformLocation)(GLuint, const GLcharRP*) = nullptr;
    void (APIENTRY* uniform1i)(GLint, GLint) = nullptr;
    void (APIENTRY* uniform1f)(GLint, GLfloat) = nullptr;
    void (APIENTRY* uniform2f)(GLint, GLfloat, GLfloat) = nullptr;
    void (APIENTRY* uniform4f)(GLint, GLfloat, GLfloat, GLfloat, GLfloat) = nullptr;
    void (APIENTRY* uniformMatrix4fv)(GLint, GLsizei, GLboolean, const GLfloat*) = nullptr;
    void (APIENTRY* blendFuncSeparate)(GLenum, GLenum, GLenum, GLenum) = nullptr;
    void (APIENTRY* activeTexture)(GLenum) = nullptr;
    void (APIENTRY* genFramebuffers)(GLsizei, GLuint*) = nullptr;
    void (APIENTRY* deleteFramebuffers)(GLsizei, const GLuint*) = nullptr;
    void (APIENTRY* bindFramebuffer)(GLenum, GLuint) = nullptr;
    void (APIENTRY* framebufferTexture2D)(GLenum, GLenum, GLenum, GLuint, GLint) = nullptr;
    void (APIENTRY* blitFramebuffer)(GLint, GLint, GLint, GLint, GLint, GLint, GLint, GLint, GLbitfield, GLenum) = nullptr;
    void (APIENTRY* getFramebufferAttachmentParameteriv)(GLenum, GLenum, GLenum, GLint*) = nullptr;
    void (APIENTRY* bindRenderbuffer)(GLenum, GLuint) = nullptr;
    void (APIENTRY* getRenderbufferParameteriv)(GLenum, GLenum, GLint*) = nullptr;
    GLenum (APIENTRY* checkFramebufferStatus)(GLenum) = nullptr;
    void (APIENTRY* drawBuffers)(GLsizei, const GLenum*) = nullptr;
    void (APIENTRY* bindSampler)(GLuint, GLuint) = nullptr;
    // GL_EXT_memory_object_win32 + GL_EXT_semaphore_win32 (Zero-Copy DX12 <-> OpenGL Interop)
    void (APIENTRY* createMemoryObjectsEXT)(GLsizei, GLuint*) = nullptr;
    void (APIENTRY* deleteMemoryObjectsEXT)(GLsizei, const GLuint*) = nullptr;
    void (APIENTRY* memoryObjectParameterivEXT)(GLuint, GLenum, const GLint*) = nullptr;
    void (APIENTRY* importMemoryWin32HandleEXT)(GLuint, GLuint64RP, GLenum, void*) = nullptr;
    void (APIENTRY* texStorageMem2DEXT)(GLenum, GLsizei, GLenum, GLsizei, GLsizei, GLuint, GLuint64RP) = nullptr;
    void (APIENTRY* genSemaphoresEXT)(GLsizei, GLuint*) = nullptr;
    void (APIENTRY* deleteSemaphoresEXT)(GLsizei, const GLuint*) = nullptr;
    void (APIENTRY* importSemaphoreWin32HandleEXT)(GLuint, GLenum, void*) = nullptr;
    void (APIENTRY* waitSemaphoreEXT)(GLuint, GLuint, const GLuint*, GLuint, const GLuint*, const GLenum*) = nullptr;
    void (APIENTRY* signalSemaphoreEXT)(GLuint, GLuint, const GLuint*, GLuint, const GLuint*, const GLenum*) = nullptr;
    void (APIENTRY* semaphoreParameterui64vEXT)(GLuint, GLenum, const GLuint64RP*) = nullptr;
    bool hasDx12Interop = false;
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
        bufferSubData = reinterpret_cast<decltype(bufferSubData)>(load("glBufferSubData"));
        enableVertexAttribArray = reinterpret_cast<decltype(enableVertexAttribArray)>(load("glEnableVertexAttribArray"));
        disableVertexAttribArray = reinterpret_cast<decltype(disableVertexAttribArray)>(load("glDisableVertexAttribArray"));
        vertexAttribPointer = reinterpret_cast<decltype(vertexAttribPointer)>(load("glVertexAttribPointer"));
        vertexAttrib2f = reinterpret_cast<decltype(vertexAttrib2f)>(load("glVertexAttrib2f"));
        vertexAttrib3f = reinterpret_cast<decltype(vertexAttrib3f)>(load("glVertexAttrib3f"));
        getProgramiv = reinterpret_cast<decltype(getProgramiv)>(load("glGetProgramiv"));
        getActiveAttrib = reinterpret_cast<decltype(getActiveAttrib)>(load("glGetActiveAttrib"));
        getAttribLocation = reinterpret_cast<decltype(getAttribLocation)>(load("glGetAttribLocation"));
        createShader = reinterpret_cast<decltype(createShader)>(load("glCreateShader"));
        shaderSource = reinterpret_cast<decltype(shaderSource)>(load("glShaderSource"));
        compileShader = reinterpret_cast<decltype(compileShader)>(load("glCompileShader"));
        getShaderiv = reinterpret_cast<decltype(getShaderiv)>(load("glGetShaderiv"));
        getShaderInfoLog = reinterpret_cast<decltype(getShaderInfoLog)>(load("glGetShaderInfoLog"));
        createProgram = reinterpret_cast<decltype(createProgram)>(load("glCreateProgram"));
        attachShader = reinterpret_cast<decltype(attachShader)>(load("glAttachShader"));
        linkProgram = reinterpret_cast<decltype(linkProgram)>(load("glLinkProgram"));
        getProgramInfoLog = reinterpret_cast<decltype(getProgramInfoLog)>(load("glGetProgramInfoLog"));
        deleteShader = reinterpret_cast<decltype(deleteShader)>(load("glDeleteShader"));
        deleteProgram = reinterpret_cast<decltype(deleteProgram)>(load("glDeleteProgram"));
        useProgram = reinterpret_cast<decltype(useProgram)>(load("glUseProgram"));
        getUniformLocation = reinterpret_cast<decltype(getUniformLocation)>(load("glGetUniformLocation"));
        uniform1i = reinterpret_cast<decltype(uniform1i)>(load("glUniform1i"));
        uniform1f = reinterpret_cast<decltype(uniform1f)>(load("glUniform1f"));
        uniform2f = reinterpret_cast<decltype(uniform2f)>(load("glUniform2f"));
        uniform4f = reinterpret_cast<decltype(uniform4f)>(load("glUniform4f"));
        uniformMatrix4fv = reinterpret_cast<decltype(uniformMatrix4fv)>(load("glUniformMatrix4fv"));
        blendFuncSeparate = reinterpret_cast<decltype(blendFuncSeparate)>(load("glBlendFuncSeparate"));
        activeTexture = reinterpret_cast<decltype(activeTexture)>(load("glActiveTexture"));
        genFramebuffers = reinterpret_cast<decltype(genFramebuffers)>(load("glGenFramebuffers"));
        deleteFramebuffers = reinterpret_cast<decltype(deleteFramebuffers)>(load("glDeleteFramebuffers"));
        bindFramebuffer = reinterpret_cast<decltype(bindFramebuffer)>(load("glBindFramebuffer"));
        framebufferTexture2D = reinterpret_cast<decltype(framebufferTexture2D)>(load("glFramebufferTexture2D"));
        blitFramebuffer = reinterpret_cast<decltype(blitFramebuffer)>(load("glBlitFramebuffer"));
        getFramebufferAttachmentParameteriv = reinterpret_cast<decltype(getFramebufferAttachmentParameteriv)>(load("glGetFramebufferAttachmentParameteriv"));
        bindRenderbuffer = reinterpret_cast<decltype(bindRenderbuffer)>(load("glBindRenderbuffer"));
        getRenderbufferParameteriv = reinterpret_cast<decltype(getRenderbufferParameteriv)>(load("glGetRenderbufferParameteriv"));
        checkFramebufferStatus = reinterpret_cast<decltype(checkFramebufferStatus)>(load("glCheckFramebufferStatus"));
        drawBuffers = reinterpret_cast<decltype(drawBuffers)>(load("glDrawBuffers"));
        bindSampler = reinterpret_cast<decltype(bindSampler)>(load("glBindSampler"));
        createMemoryObjectsEXT = reinterpret_cast<decltype(createMemoryObjectsEXT)>(load("glCreateMemoryObjectsEXT"));
        deleteMemoryObjectsEXT = reinterpret_cast<decltype(deleteMemoryObjectsEXT)>(load("glDeleteMemoryObjectsEXT"));
        memoryObjectParameterivEXT = reinterpret_cast<decltype(memoryObjectParameterivEXT)>(load("glMemoryObjectParameterivEXT"));
        importMemoryWin32HandleEXT = reinterpret_cast<decltype(importMemoryWin32HandleEXT)>(load("glImportMemoryWin32HandleEXT"));
        texStorageMem2DEXT = reinterpret_cast<decltype(texStorageMem2DEXT)>(load("glTexStorageMem2DEXT"));
        genSemaphoresEXT = reinterpret_cast<decltype(genSemaphoresEXT)>(load("glGenSemaphoresEXT"));
        deleteSemaphoresEXT = reinterpret_cast<decltype(deleteSemaphoresEXT)>(load("glDeleteSemaphoresEXT"));
        importSemaphoreWin32HandleEXT = reinterpret_cast<decltype(importSemaphoreWin32HandleEXT)>(load("glImportSemaphoreWin32HandleEXT"));
        waitSemaphoreEXT = reinterpret_cast<decltype(waitSemaphoreEXT)>(load("glWaitSemaphoreEXT"));
        signalSemaphoreEXT = reinterpret_cast<decltype(signalSemaphoreEXT)>(load("glSignalSemaphoreEXT"));
        semaphoreParameterui64vEXT = reinterpret_cast<decltype(semaphoreParameterui64vEXT)>(load("glSemaphoreParameterui64vEXT"));
        hasDx12Interop = (createMemoryObjectsEXT && deleteMemoryObjectsEXT && memoryObjectParameterivEXT &&
                          importMemoryWin32HandleEXT && texStorageMem2DEXT &&
                          genSemaphoresEXT && deleteSemaphoresEXT && importSemaphoreWin32HandleEXT &&
                          waitSemaphoreEXT && signalSemaphoreEXT && semaphoreParameterui64vEXT);
        loaded = (genVertexArrays && deleteVertexArrays && bindVertexArray &&
                  genBuffers && deleteBuffers && bindBuffer && bufferData &&
                  enableVertexAttribArray && disableVertexAttribArray && vertexAttribPointer &&
                  vertexAttrib2f && vertexAttrib3f && getProgramiv && getActiveAttrib && getAttribLocation &&
                  createShader && shaderSource && compileShader && getShaderiv && createProgram &&
                  attachShader && linkProgram && deleteShader && deleteProgram && useProgram &&
                  getUniformLocation && uniform1i && uniform1f && uniform2f && uniform4f &&
                  uniformMatrix4fv && blendFuncSeparate && activeTexture);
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

    bool ensure(unsigned targetSize, int slotIdx = 0) {
        if (size == targetSize && color && depth) return true;
        auto renderer = MRenderer::theRenderer();
        auto mgr = renderer ? renderer->getRenderTargetManager() : nullptr;
        if (!mgr || targetSize < 256 || targetSize > 4096) return false;

        MString cName = MString("ReaPencilToonShadowColor_") + slotIdx;
        MString dName = MString("ReaPencilToonShadowDepth_") + slotIdx;
        MRenderTargetDescription cDesc(cName, targetSize, targetSize, 1, kR32_FLOAT, 0, false);
        MRenderTargetDescription dDesc(dName, targetSize, targetSize, 1, kD24S8, 0, false);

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

static constexpr int kMaxPbrLights = 256;
static constexpr int kMaxVp2PbrLights = 16;
static constexpr int kMaxShadowSlots = 4;

struct PbrLightSlot {
    int type = 0; // 0=dir, 1=point, 2=spot, 3=area
    float posType[4] = {0.0f, 0.0f, 0.0f, 0.0f};
    float dirFlags[4] = {0.0f, -1.0f, 0.0f, 0.0f};
    float colorInt[4] = {1.0f, 1.0f, 1.0f, 1.0f};
    float extra[4] = {0.0f, 0.0f, 0.0f, 0.0f};
    float axisU[4] = {1.0f, 0.0f, 0.0f, 1.0f};
    float axisV[4] = {0.0f, 1.0f, 0.0f, 1.0f};
    float decay[4] = {-1.0f, -1.0f, -1.0f, -1.0f}; // aiLightDecay: nearStart, nearEnd, farStart, farEnd (<0 disabled)
    bool castShadows = false;
    float shadowDensity = 1.0f;
    float quadRoundness = 0.0f;   // Arnold aiAreaLight aiRoundness (0..1)
    float quadSoftEdge = 0.0f;    // Arnold aiAreaLight aiSoftEdge (0..1)
    float coneOuterRad = 1.0f;
    int shadowSlot = -1;
    float volumeScale = 1.0f;     // Arnold aiVolume multiplier
    float indirectScale = 1.0f;   // Arnold aiIndirect multiplier
    bool castVolShadows = true;   // Arnold aiCastVolumetricShadows
    int goboTexId = -1;           // Arnold aiGobo slidemap bindless texture ID
    float goboDensity = 0.0f;     // Arnold aiGobo density (0..1)
    uint32_t blockerMaskLo = 0u;  // aiLightBlocker bitmask 0..31
    uint32_t blockerMaskHi = 0u;  // aiLightBlocker bitmask 32..63
    MDagPath dagPath;             // Maya light shape DAG path (for MLightLinks)
    float meshLightRadius = 0.0f; // World bounding radius for aiMeshLight / mesh_light
    bool meshLightVisible = false; // Arnold aiMeshLight.lightVisible (camera visibility)
    bool meshLightShowOrig = false; // Arnold aiMeshLight.showOriginalMesh
    bool meshLightHasTlasSurface = false; // True if TLAS has emissive surface for camera/glossy MIS
    MDagPath meshLightMeshPath;   // Source polygon mesh DAG path for aiMeshLight / mesh_light
};

struct ShadowSlotState {
    ShadowTargets targets;
    MMatrix view;
    MMatrix proj;
    MMatrix viewProj;
    float params[4] = {0.05f, 100.0f, 1.0f / 2048.0f, 1.0f};
    bool isPersp = false;
    float invFar = 0.001f;
    bool readyThisFrame = false;
    bool valid = false;
    bool everRendered = false;
    int cachedType = -1;
    float cachedPos[3] = {0.0f, 0.0f, 0.0f};
    float cachedDir[3] = {0.0f, 0.0f, 0.0f};
    float cachedFov = 0.0f;
    unsigned cachedRes = 0;
    unsigned cachedGeomGen = ~0u;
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
static unsigned gUploadedMatRev = ~0u;
static unsigned gSceneGeomGeneration = 0;
static std::string gLastError;

struct UdimSetSlot {
    int32_t minU = 0;
    int32_t minV = 0;
    int32_t cols = 0;
    int32_t rows = 0;
    int32_t fallbackTexId = -1;
    std::vector<int32_t> tiles;
};

static std::vector<TextureSlot> gTextures;
static std::vector<UdimSetSlot> gUdimSlots;

static int resolveVp2TexId(int texId) {
    if (texId >= reatoon_rtx::kUdimTexIdBase) {
        size_t idx = static_cast<size_t>(texId - reatoon_rtx::kUdimTexIdBase);
        if (idx < gUdimSlots.size()) return gUdimSlots[idx].fallbackTexId;
        return -1;
    }
    return texId;
}

// Thread-safe CPU bilinear sampler over signed FP16 gTextures[] and UDIM sets gUdimSlots[] for 3D displacement.
static bool sampleCpuTextureBilinear(int texOrUdimId, float u, float v, float outRgba[4]) {
    outRgba[0] = outRgba[1] = outRgba[2] = 0.0f;
    outRgba[3] = 1.0f;
    if (texOrUdimId < 0) return false;
    int concreteId = texOrUdimId;
    bool isUdim = false;
    float lu = u, lv = v;
    if (texOrUdimId >= reatoon_rtx::kUdimTexIdBase) {
        isUdim = true;
        const size_t uidx = static_cast<size_t>(texOrUdimId - reatoon_rtx::kUdimTexIdBase);
        if (uidx >= gUdimSlots.size()) return false;
        const auto& us = gUdimSlots[uidx];
        const int32_t tu = static_cast<int32_t>(std::floor(u));
        const int32_t tv = static_cast<int32_t>(std::floor(v));
        lu = u - static_cast<float>(tu);
        lv = v - static_cast<float>(tv);
        const int32_t cx = tu - us.minU;
        const int32_t cy = tv - us.minV;
        concreteId = -1;
        if (cx >= 0 && cx < us.cols && cy >= 0 && cy < us.rows) {
            const size_t flat = static_cast<size_t>(cy) * static_cast<size_t>(us.cols) + static_cast<size_t>(cx);
            if (flat < us.tiles.size()) concreteId = us.tiles[flat];
        }
        if (concreteId < 0) concreteId = us.fallbackTexId;
    }
    if (concreteId < 0 || static_cast<size_t>(concreteId) >= gTextures.size()) return false;
    const auto& slot = gTextures[static_cast<size_t>(concreteId)];
    if (slot.width == 0u || slot.height == 0u) return false;

    const float wF = static_cast<float>(slot.width);
    const float hF = static_cast<float>(slot.height);
    if (isUdim) {
        lu = std::clamp(lu, 0.0f, 1.0f);
        lv = std::clamp(lv, 0.0f, 1.0f);
    } else {
        lu = lu - std::floor(lu);
        lv = lv - std::floor(lv);
    }
    const float fx = lu * wF - 0.5f;
    const float fy = lv * hF - 0.5f;
    int x0 = static_cast<int>(std::floor(fx));
    int y0 = static_cast<int>(std::floor(fy));
    const float wx = fx - static_cast<float>(x0);
    const float wy = fy - static_cast<float>(y0);
    int x1 = x0 + 1;
    int y1 = y0 + 1;
    const int iw = static_cast<int>(slot.width);
    const int ih = static_cast<int>(slot.height);
    if (isUdim) {
        x0 = std::clamp(x0, 0, iw - 1);
        x1 = std::clamp(x1, 0, iw - 1);
        y0 = std::clamp(y0, 0, ih - 1);
        y1 = std::clamp(y1, 0, ih - 1);
    } else {
        x0 = ((x0 % iw) + iw) % iw;
        x1 = ((x1 % iw) + iw) % iw;
        y0 = ((y0 % ih) + ih) % ih;
        y1 = ((y1 % ih) + ih) % ih;
    }

    auto fetchPx = [&](int px, int py, float dst[4]) {
        const size_t idx = (static_cast<size_t>(py) * static_cast<size_t>(slot.width) + static_cast<size_t>(px));
        if (!slot.rtxRgba16f.empty() && (idx * 4u + 3u) < slot.rtxRgba16f.size()) {
            const uint16_t* p = slot.rtxRgba16f.data() + idx * 4u;
            dst[0] = halfToFloatScalarVp(p[0]);
            dst[1] = halfToFloatScalarVp(p[1]);
            dst[2] = halfToFloatScalarVp(p[2]);
            dst[3] = halfToFloatScalarVp(p[3]);
        } else if (!slot.rgba.empty() && (idx * 4u + 3u) < slot.rgba.size()) {
            const float* p = slot.rgba.data() + idx * 4u;
            dst[0] = p[0]; dst[1] = p[1]; dst[2] = p[2]; dst[3] = p[3];
        } else if (slot.isMaskR8 && idx < slot.r8.size()) {
            float val = static_cast<float>(slot.r8[idx]) * (1.0f / 255.0f);
            dst[0] = dst[1] = dst[2] = val; dst[3] = 1.0f;
        } else {
            dst[0] = dst[1] = dst[2] = 0.0f; dst[3] = 1.0f;
        }
    };

    float c00[4], c10[4], c01[4], c11[4];
    fetchPx(x0, y0, c00);
    fetchPx(x1, y0, c10);
    fetchPx(x0, y1, c01);
    fetchPx(x1, y1, c11);
    const float w00 = (1.0f - wx) * (1.0f - wy);
    const float w10 = wx * (1.0f - wy);
    const float w01 = (1.0f - wx) * wy;
    const float w11 = wx * wy;
    for (int c = 0; c < 4; ++c) {
        outRgba[c] = c00[c] * w00 + c10[c] * w10 + c01[c] * w01 + c11[c] * w11;
    }
    return true;
}
static std::vector<std::unique_ptr<ToonBucket>> gPendingBuckets;
static std::vector<std::unique_ptr<ToonBucket>> gActiveBuckets;
static std::unordered_map<unsigned long long, MeshMaterialLookup> gPendingMeshMap;
static std::unordered_map<unsigned long long, MeshMaterialLookup> gActiveMeshMap;
static MSelectionList gPendingToonObjects;
static MSelectionList gActiveToonObjects;
static MSelectionList gActiveOpaqueToonObjects;
static MSelectionList gActiveTransparentToonObjects;
static MSelectionList gActiveAiToonAllObjects;
static MSelectionList gActiveAiToonOpaqueObjects;
static MSelectionList gActiveAiToonTransparentObjects;
static MSelectionList gShadowCasterObjects;
static bool gHasOpaqueToon = false;
static bool gHasTransparentToon = false;
static bool gHasMultiShaderOpaque = false;
static bool gHasMultiShaderTransparent = false;
static bool gHasAiToonOpaque = false;
static bool gHasAiToonTransparent = false;
static bool gHasAiToonMultiOpaque = false;
static bool gHasAiToonMultiTransparent = false;
static bool gInInteractionThisFrame = false;
static bool gTransparentPassActive = false;
static MSelectionList gNonToonObjects;
static bool gHasNonToonObjects = false;

// Single shared shader for consolidated single-pass ToonScenePass
static MShaderInstance* gToonShader = nullptr;
// Dedicated shader (no preDraw callback) for per-face multi-shader meshes
static MShaderInstance* gMultiFaceShader = nullptr;
// Comfortable dark-gray clay shader for background/live objects during Quad Draw
static MShaderInstance* gQuadDrawClayShader = nullptr;
// Maya stock default-material shader when "Use Default Material" is active
static MShaderInstance* gDefaultMatShader = nullptr;
static MSelectionList gQuadDrawBgObjects;
static MSelectionList gQuadDrawActiveObjects;
static bool gHasQuadDrawBg = false;
static bool gHasQuadDrawActive = false;
static bool gQuadDrawActive = false;
static bool gModelingToolActive = false;
static bool gQuadDrawCheckedOnce = false;
static int gQuadDrawOverrideMode = -1;   // -1=auto (ToolChanged), 0=force off, 1=force on
static int gDefaultMatOverrideMode = -1; // -1=auto (kDefaultMaterial), 0=force off, 1=force on
static MCallbackId gToolChangedCbId = 0;
static std::unordered_map<unsigned long long, std::unique_ptr<MultiShaderGpuMesh>> gMultiShaderMeshes;
static int gLastBoundBucket = -2;
static bool gLastPassAllowedValid = false;
static bool gLastPassAllowed = false;
static unsigned gLastFrameLightBound = ~0u;

// Fallback per-bucket shaders ONLY if Maya ever merges different materials into one draw call
static bool gForceMultiPass = false;
static std::unordered_map<MShaderInstance*, int> gShaderToBucketIdx;
static std::vector<MShaderInstance*> gMultiShaders;

static int gLightCount = 0;
static LightSlot gLights[4];

// PBR Multi-Light & SkyDome IBL runtime state
static bool gHasPbrBuckets = false;
static int gPbrLightCount = 0;
static PbrLightSlot gPbrLights[kMaxPbrLights];
static std::unordered_map<std::string, std::pair<int, float>> gLightGoboMap;
static std::vector<reatoon_rtx::RtxLightBlocker> gRtxLightBlockers;
static std::vector<reatoon_rtx::RtxMeshLightTri> gRtxMeshLightTris;
struct RtxLiveMeshLight {
    MDagPath meshPath;
    uint32_t instMeshIdx = 0u;
    int32_t matIdx = -1;
    int lightSlotIdx = -1;
};
static std::vector<RtxLiveMeshLight> gRtxLiveMeshLights;
static uint64_t gRtxUploadedMeshLightSig = 0ull;
static uint64_t gRtxUploadedMeshLightLiveSig = 0ull;

static bool gSkyIblUploaded = false;
static bool gSkyDomeActive = false;
static bool gSkyCastShadows = true;
static int gSkyEnvTexId = -1;
static float gSkyBandCount = 5.0f;
static float gSkySH[9 * 4] = {};
static MMatrix gSkyInvRot;
static float gSkyParams[4] = {1.0f, 1.0f, 1.0f, 5.0f};
static float gSkyColorTint[4] = {1.0f, 1.0f, 1.0f, 1.0f};
static uint32_t gSkyCameraVis = 0;
static float gSkyVolumeScale = 0.0f;

// Hardware DXR 1.1 RTX Path Tracer state (used automatically for aiStandardSurface when DXR 1.1 GPU is present)
static bool gRtxEnabled = true;
static bool gRtxInitTried = false;
static bool gRtxActiveThisFrame = false;
static reatoon_rtx::RtxEngine gRtxEngine;
static unsigned gRtxUploadedRev = ~0u;
static unsigned gRtxUploadedGeomGen = ~0u;
static uint64_t gRtxUploadedVisHash = 0ull;
static bool gRtxUploadedHasIso = false;
static bool gRtxUploadedHasAnyMesh = false;
static bool gRtxDynamicResEnabled = true;
static bool gRtxSmoothMeshEnabled = true;
static bool gRtxDeformedThisFrame = false;
static unsigned gRtxConsecDeformFrames = 0u;
static bool gRtxLastFrameHalfRes = false;

struct RtxDynMeshBinding {
    unsigned long long key = 0;
    MDagPath dagPath;
    uint32_t numPts = 0;
    uint32_t numPolys = 0;
    uint32_t groupSlot = 0;          // 0=both, 1=shadowOnly, 2=primaryOnly
    uint32_t localVertOffset = 0;    // offset within its dynGroup
    uint32_t globalDynVertOffset = 0; // offset within gRtxDynVerts / gRtxOverlayDynVerts
    uint32_t vertCount = 0;
    uint64_t lastPoseHash = 0;
    uint64_t lastQuickPoseHash = 0;
    bool hasQuickPoseHash = false;
    uint64_t lastUvHash = 0;
    uint8_t rawNormMode = 0;         // 0=fallback getNormals, 1=zero-copy getRawNormals (face-vertex order)
    uint32_t rawNormCount = 0;
    bool isSmoothMesh = false;
    int smoothSig = 0;
    bool wasVisible = true;
    std::string uvSet0;
    std::string uvSet1;
    std::vector<uint32_t> cornerVertIds;
    std::vector<int32_t> cornerNormIds;
    std::vector<int32_t> cornerRawNormIds;
    std::vector<int32_t> cornerUvIds;
    std::vector<int32_t> cornerUv1Ids;
    int dispMode = 0;
    bool isDisplacedSubdiv = false;
    std::vector<float> dispScalar;
    std::vector<float> dispVec;
};
static double gLastRtxSyncTime = -1e30;
static unsigned gLastRtxSyncFrame = 0u;
static uint64_t gLastRtxSyncSelHash = 0ull;
static std::unordered_set<unsigned long long> gRtxDynamicMeshKeys;
static std::unordered_set<unsigned long long> gRtxOverlayDynKeys;
static std::unordered_map<unsigned long long, uint64_t> gRtxStaticPoseHashes;
static std::vector<RtxDynMeshBinding> gRtxDynBindings;
static std::vector<reatoon_rtx::RtxVertex> gRtxDynVerts;
static std::vector<RtxDynMeshBinding> gRtxOverlayDynBindings;
static std::vector<reatoon_rtx::RtxVertex> gRtxOverlayDynVerts;
static bool gWireOnShadedThisFrame = false;
static bool gHasSelectedMeshComponents = false;
static MSelectionList gOverlayNonMeshCache;
static MUint64 gOverlayNonMeshTypeMask = 0;
static bool gOverlayHasUnexcludableItem = false;
static MSelectionList gOverlayImagePlaneCache;
static MSelectionList gOverlayFrameSet;
static bool gUseOverlayObjectSet = false;
static bool gOverlayUseDirectCache = false;
static bool gHasOverlayImagePlanes = false;
static unsigned gImagePlaneCacheRev = ~0u;
static unsigned gImagePlaneCacheFrame = ~0u;
static unsigned gOverlayCacheRev = ~0u;
static unsigned gOverlayCacheGeomGen = ~0u;
static unsigned gOverlayCacheFrame = ~0u;

// Persistent lightweight CPU thread pool for parallel vertex/normal/UV scatter (pure CPU math only, zero Maya API calls on workers)
class RtxWorkerPool {
    std::vector<std::thread> workers;
    std::mutex callMtx;
    std::mutex mtx;
    std::condition_variable cvWork;
    std::condition_variable cvDone;
    const std::function<void(uint32_t)>* curTask = nullptr;
    std::atomic<uint32_t> nextIdx{0u};
    uint32_t totalTasks = 0u;
    uint32_t generation = 0u;
    uint32_t pendingWorkers = 0u;
    bool stopping = false;
    bool initialized = false;

    void ensureInit() {
        if (initialized) return;
        initialized = true;
        unsigned hw = std::thread::hardware_concurrency();
        unsigned nThreads = (hw >= 4u) ? std::min<unsigned>(hw - 1u, 15u) : 1u;
        workers.reserve(nThreads);
        for (unsigned t = 0; t < nThreads; ++t) {
            workers.emplace_back([this]() {
                uint32_t myGen = 0u;
                while (true) {
                    const std::function<void(uint32_t)>* taskPtr = nullptr;
                    uint32_t n = 0u;
                    {
                        std::unique_lock<std::mutex> lk(mtx);
                        cvWork.wait(lk, [&]() { return stopping || generation != myGen; });
                        if (stopping) return;
                        myGen = generation;
                        taskPtr = curTask;
                        n = totalTasks;
                    }
                    if (taskPtr) {
                        while (true) {
                            uint32_t idx = nextIdx.fetch_add(1u, std::memory_order_relaxed);
                            if (idx >= n) break;
                            (*taskPtr)(idx);
                        }
                    }
                    {
                        std::lock_guard<std::mutex> lk(mtx);
                        if (pendingWorkers > 0u && --pendingWorkers == 0u) {
                            cvDone.notify_one();
                        }
                    }
                }
            });
        }
    }

public:
    uint32_t workerCount() const {
        unsigned hw = std::thread::hardware_concurrency();
        return (hw >= 4u) ? std::min<unsigned>(hw, 16u) : 2u;
    }

    void parallelFor(uint32_t count, const std::function<void(uint32_t)>& fn) {
        if (count == 0u) return;
        if (count == 1u) {
            fn(0u);
            return;
        }
        // Try-lock prevents races/deadlocks if called concurrently from Python ThreadPoolExecutor threads!
        std::unique_lock<std::mutex> callLk(callMtx, std::try_to_lock);
        if (!callLk.owns_lock()) {
            for (uint32_t i = 0; i < count; ++i) fn(i);
            return;
        }
        ensureInit();
        if (workers.empty()) {
            for (uint32_t i = 0; i < count; ++i) fn(i);
            return;
        }
        {
            std::lock_guard<std::mutex> lk(mtx);
            curTask = &fn;
            totalTasks = count;
            nextIdx.store(0u, std::memory_order_relaxed);
            // Count ALL workers upfront before notify_all so main thread can NEVER finish early
            // and clear curTask while a waking worker has yet to enter this generation!
            pendingWorkers = static_cast<uint32_t>(workers.size());
            ++generation;
        }
        cvWork.notify_all();
        // Main thread participates as a worker too
        while (true) {
            uint32_t idx = nextIdx.fetch_add(1u, std::memory_order_relaxed);
            if (idx >= count) break;
            fn(idx);
        }
        std::unique_lock<std::mutex> lk(mtx);
        cvDone.wait(lk, [&]() { return pendingWorkers == 0u; });
        curTask = nullptr;
        totalTasks = 0u;
    }

    void shutdown() {
        std::lock_guard<std::mutex> callLk(callMtx);
        {
            std::lock_guard<std::mutex> lk(mtx);
            if (!initialized || stopping) return;
            stopping = true;
        }
        cvWork.notify_all();
        for (auto& w : workers) {
            if (w.joinable()) w.join();
        }
        workers.clear();
        initialized = false;
        stopping = false;
        pendingWorkers = 0u;
        curTask = nullptr;
        totalTasks = 0u;
    }
};
static RtxWorkerPool gWorkerPool;

// Per-mesh static RTX geometry cache: avoids re-extracting 100s of unchanged meshes via MFnMesh
// whenever a single object is added, duplicated, deleted, or toggled in visibility!
struct RtxCachedMeshGeom {
    uint64_t poseHash = 0;
    uint64_t uvHash = 0;
    uint64_t matSig = 0;
    std::string uvSet0;
    std::string uvSet1;
    std::vector<reatoon_rtx::RtxVertex> vertices;
    std::vector<uint32_t> opaqueIndices;
    std::vector<uint32_t> opaqueTriMats;
    std::vector<uint32_t> nonOpaqueIndices;
    std::vector<uint32_t> nonOpaqueTriMats;
    std::vector<int32_t> cornerUvIds;
    std::vector<int32_t> cornerUv1Ids;
    int dispMode = 0;
    bool isDisplacedSubdiv = false;
    std::vector<float> dispScalar;
    std::vector<float> dispVec;
};
static std::unordered_map<unsigned long long, RtxCachedMeshGeom> gRtxMeshGeomCache;

struct RtxCachedDynGeom {
    uint64_t poseHash = 0;
    uint64_t uvHash = 0;
    uint64_t matSig = 0;
    uint32_t numPts = 0;
    uint32_t numPolys = 0;
    uint8_t rawNormMode = 0;
    uint32_t rawNormCount = 0;
    bool isSmoothMesh = false;
    int smoothSig = 0;
    bool wasVisible = true;
    std::string uvSet0;
    std::string uvSet1;
    std::vector<reatoon_rtx::RtxVertex> vertices;
    std::vector<uint32_t> opaqueIndices;
    std::vector<uint32_t> opaqueTriMats;
    std::vector<uint32_t> nonOpaqueIndices;
    std::vector<uint32_t> nonOpaqueTriMats;
    std::vector<uint32_t> cornerVertIds;
    std::vector<int32_t> cornerNormIds;
    std::vector<int32_t> cornerRawNormIds;
    std::vector<int32_t> cornerUvIds;
    std::vector<int32_t> cornerUv1Ids;
    int dispMode = 0;
    bool isDisplacedSubdiv = false;
    std::vector<float> dispScalar;
    std::vector<float> dispVec;
};
static std::unordered_map<unsigned long long, RtxCachedDynGeom> gRtxDynGeomCache;
static std::unordered_map<unsigned long long, uint64_t> gRtxStaticQuickHashes;
static std::vector<MDagPath> gCachedDirLightPaths;
static unsigned gCachedDirLightRev = ~0u;
static unsigned gCachedDirLightFrame = ~0u;
static std::vector<MDagPath> gCachedPbrLightPaths;
static unsigned gCachedPbrLightRev = ~0u;
static unsigned gCachedPbrLightFrame = ~0u;
static bool gCachedHasInstancers = false;
static unsigned gCachedInstRev = ~0u;
static unsigned gCachedInstFrame = ~0u;

// Real-Time Proxy (aiStandIn / gpuCache / USD) & MASH Instancer (MFnInstancer) Hardware DXR 1.1 Instancing State
struct RtxProxyAssetData {
    std::string key;
    reatoon_rtx::RtxGeometryGroup geom;
    std::vector<reatoon_rtx::RtxMaterial> materials;
};
struct RtxProxyNodeRecord {
    std::string dagPathStr;
    MDagPath dagPath;
    unsigned long long dagKey = 0;
    std::string assetKey;
    std::string overrideSgName;
    bool forceOverrideShader = false;
};
struct RtxLiveProxyBinding {
    MDagPath dagPath;
    uint32_t instMeshIdx = 0;
    uint8_t instanceMask = 0x07;
    int32_t overrideMatIdx = -1;
};
struct RtxLiveRigidMesh {
    unsigned long long key = 0;
    MDagPath dagPath;
    uint32_t instMeshIdx = 0;
    int32_t overrideMatIdx = -1;
    const MeshMaterialLookup* cachedEntry = nullptr;
    unsigned cachedEntryRev = ~0u;
    bool pvCsResolved = false;
    bool cachedPv = true;
    bool cachedCs = true;
    bool pvAnim = false;
    bool csAnim = false;
};
struct RtxProtoSubInstance {
    uint32_t instMeshIdx = 0;
    MMatrix relMat;
    bool hasRelMat = false;
    int32_t overrideMatIdx = -1;
};
struct RtxLiveInstancerBinding {
    MDagPath instancerPath;
    uint8_t instanceMask = 0x07;
    std::unordered_map<unsigned long long, std::vector<RtxProtoSubInstance>> protoMap;
    // Cached instance transforms to avoid 100ms+ MFnInstancer::allInstances() on static forests every frame
    std::vector<reatoon_rtx::RtxInstanceDesc> cachedDescs;
    uint64_t cachedHash = 0ull;
    double lastWorldMat[16] = {};
    double lastEvalTime = -1e30;
    uint32_t unchangedTimeFrames = 0u;
    bool hasCache = false;
    bool confirmedStatic = false;
    unsigned lastBucketRev = ~0u;
};
static std::unordered_map<std::string, RtxProxyAssetData> gRtxPendingProxyAssets;
static std::unordered_map<std::string, RtxProxyAssetData> gRtxActiveProxyAssets;
static std::vector<RtxProxyNodeRecord> gRtxPendingProxyNodes;
static std::vector<RtxProxyNodeRecord> gRtxActiveProxyNodes;
static std::unordered_map<unsigned long long, size_t> gRtxProxyNodeByDagKey;
static std::vector<RtxLiveRigidMesh> gRtxLiveRigidMeshes;
static std::unordered_set<unsigned long long> gRtxRigidAnimKeys;
static std::vector<reatoon_rtx::RtxToonData> gRtxActiveToonData;
static unsigned gRtxProxyRevision = 0;
static unsigned gRtxUploadedProxyRev = ~0u;
static uint64_t gRtxUploadedInstHash = 0ull;
static std::vector<RtxLiveProxyBinding> gRtxLiveProxies;
static std::vector<RtxLiveInstancerBinding> gRtxLiveInstancers;
static int gRtxSkyW = 0;
static int gRtxSkyH = 0;
static std::vector<float> gRtxSkyRgba;
static bool gRtxSkyDirty = false;
static uint32_t gRtxSppInteractive = 1;
static uint32_t gRtxSppIdle = 4;
static uint32_t gRtxTargetSamples = 256;
static uint32_t gRtxBatchSpp = 64;
static uint32_t gRtxMaxBounces = 5;
static bool gRtxDenoise = true;
static uint32_t gRtxDenoiseMode = 3; // 0=Off, 1=GPU A-Trous, 2=Hybrid (GPU A-Trous + Intel OIDN AI), 3=NVIDIA DLSS Ray Reconstruction (RR2)
static uint32_t gRtxUpscaler = 0; // 0 = DLSS, 1 = FSR, 2 = XeSS.
static uint64_t gFsrFgPresented = 0;
static uint32_t gRtxDlssMode = 4;    // 0=Off, 1=DLAA(100%), 2=Quality(67%), 3=Balanced(58%), 4=Performance(50%), 5=UltraPerf(33%)
static uint32_t gRtxDlssFgMode = 0;  // 0=Off, 1=Auto (Match Display Hz), 2=2x, 3=3x, 4=4x, 5=5x, 6=6x (Playback only)
static uint32_t gRtxOrbitBoostMode = 1; // 0=Off (full quality), 1=Fast Orbit (fast rays, 0 extra VRAM), 2=Hybrid 120fps (Fast Orbit + Async 3D Reprojection)
static int gRtxForceInteractionMode = -1; // -1=auto, 0=force off, 1=force interactive+fastMotion (test hook)
static int gRtxForcePlaybackMode = -1;    // -1=auto (MAnimControl::isPlaying), 0=force off, 1=force on (test hook)

// NVIDIA DLSS Frame Generation playback burst & pacing state
struct RtxFgBurstFrame {
    std::vector<uint16_t> rgba16f;
    GLuint glTex = 0; // Non-zero when backed directly by a Zero-Copy DX12 <-> GL shared texture
    uint32_t w = 0;
    uint32_t h = 0;
    bool isReal = false;
};

struct RtxFgBurstState {
    std::vector<RtxFgBurstFrame> frames;
    size_t nextIndex = 0;
    double timelineTime = 0.0;
    double camWorld[16] = {};
    bool camWorldValid = false;
    uint32_t displayW = 0;
    uint32_t displayH = 0;
    uint64_t sceneGen = 0;
    double subIntervalMs = 10.0;
    std::chrono::steady_clock::time_point burstDeadline = {};
    bool hasBurstDeadline = false;
    std::chrono::steady_clock::time_point nextPresentTime = {};
    bool hasNextPresentTime = false;
    bool bakedBgOnMiss = false;
    bool rtxOwnsAll = true;
    bool dlssActive = false;
    bool isFullViewport = false;
    bool zeroCopy = false;
    GLuint zcDepthTex = 0;
    std::string panelName;
    std::vector<float> depth32f;

    bool hasPending() const { return nextIndex < frames.size(); }
    void clear() {
        frames.clear();
        nextIndex = 0;
        camWorldValid = false;
        hasBurstDeadline = false;
        hasNextPresentTime = false;
        isFullViewport = false;
        zeroCopy = false;
        zcDepthTex = 0;
        panelName.clear();
        depth32f.clear();
    }
};

static bool gUseFullViewportFgThisFrame = false;
static std::string gSetupPanelNameThisFrame;
static uint64_t gCameraViewId = 0;
static std::string gTemporalPanel;
static MDagPath gTemporalCamera;
static bool gTemporalOrtho = false;
static GLuint gFullFgProg = 0;
static GLint gFullFgLocColor = -1;
static GLint gFullFgLocDepth = -1;
static GLint gFullFgLocWriteDepth = -1;
static GLuint gFullFgCopyProg = 0;
static GLint gFullFgCopyLocColor = -1;
static GLint gFullFgCopyLocDepth = -1;
static GLint gFullFgCopyLocHasDepth = -1;
static GLuint gFullFgZcFbo = 0;
static GLuint gFullFgZcFboColTex = 0;
static GLuint gFullFgZcFboDepTex = 0;
static uint64_t gFullFgZcFboColGen = 0;
static uint64_t gFullFgZcFboDepGen = 0;
static bool gFullFgZcDisabled = false;
static GLuint gFullFgColorTex = 0;
static uint32_t gFullFgColorW = 0;
static uint32_t gFullFgColorH = 0;
static GLuint gFullFgDepthTex = 0;
static uint32_t gFullFgDepthW = 0;
static uint32_t gFullFgDepthH = 0;
static GLuint gFullFgResolveFbo = 0;
static GLuint gFullFgResolveColorTex = 0;
static GLuint gFullFgResolveDepthTex = 0;
static uint32_t gFullFgResolveW = 0;
static uint32_t gFullFgResolveH = 0;
static GLint gFullFgResolveDepthFmt = 0;
static std::vector<uint16_t> gFullFgReadColor;
static std::vector<float> gFullFgReadDepth;

static RtxFgBurstState gRtxFgBurst;
static uint32_t gRtxFgPresentedSubFrames = 0u;
static uint32_t gRtxFgGeneratedTotal = 0u;
static uint32_t gRtxFgDroppedSubFrames = 0u;
static uint64_t gRtxFailedVisHash = 0ull;
static unsigned gRtxFailedRev = ~0u;
static unsigned gRtxFailedProxyRev = ~0u;
static bool gRtxHasUploadFailure = false;
static uint32_t gRtxDlssFgActiveMult = 1u;
static bool gRtxPrevFramePlaying = false;
static bool gRtxHasPrevPlaybackTime = false;
static double gRtxPrevPlaybackTime = 0.0;
static int gRtxPrevPlaybackDir = 0;
static std::chrono::steady_clock::time_point gRtxLastPlaybackRealTick = {};
static double gRtxPlaybackEmaIntervalMs = 41.67;
static double gRtxPlaybackRealRenderMs = 0.0;
static bool gRtxCurrentFrameIsRealPlayback = false;
static uint32_t gRtxPlaybackRealFrames = 0u;
static uint32_t gRtxFgAutoCurMult = 2u;
static uint32_t gRtxFgAutoCandidateMult = 2u;
static uint32_t gRtxFgAutoCandidateFrames = 0u;
static bool gRtxFgPresentingSubFrame = false;
static std::string gRtxDlssFgCachedInfo;
static std::string gRtxGpuCachedName;
static float gRtxBgC1[3] = {0.36f, 0.36f, 0.36f};
static float gRtxBgC2[3] = {0.10f, 0.10f, 0.10f};
static bool gRtxBgGradient = false;
static bool gRtxCamBasisValid = false;
static float gRtxCamRight[3] = {1.0f, 0.0f, 0.0f};
static float gRtxCamUp[3] = {0.0f, 1.0f, 0.0f};
static float gRtxCamFwd[3] = {0.0f, 0.0f, -1.0f};
static float gRtxCamNear = 0.1f;
static float gRtxCamFar = 10000.0f;
static float gRtxCamFovY = 0.6f;
static bool gRtxCamIsOrtho = false;
static double gRtxSetupCamWorld[16] = {};
static bool gRtxSetupCamWorldValid = false;

// Camera Depth of Field (DOF: Arnold persp_camera & Maya native Camera DOF auto-sync)
struct CameraDofState {
    bool enabled = false;
    float focusDist = 5.0f;       // world-space flat focus plane distance along camFwd
    float apertureRadius = 0.0f;  // world-space thin-lens aperture radius
    uint32_t blades = 0u;         // 0..2 = circular, 3..40 = N-sided polygon
    float rotationRad = 0.0f;     // aperture blade rotation in radians
    float curvature = 0.0f;       // blade curvature (-20..20, 0 = straight)
    float aspectRatio = 1.0f;     // anamorphic aspect ratio (>0, default 1.0)
};
static bool gDofSettingEnabled = true;          // ReaPencil Preview Settings master toggle
static CameraDofState gFrameDof;                // Resolved active camera DOF state for current frame
static bool gUseRaytracedDofThisFrame = false;  // Pure RTX stationary thin-lens physical DOF
static bool gUsePostDofThisFrame = false;       // GPU Bokeh CameraDofPass (aiToon / hybrid / VP2 / orbit / playback)
static double gDofPrevCamWorld[16] = {};
static bool gDofHasPrevCamWorld = false;
static std::chrono::steady_clock::time_point gDofLastMotionTime{};
static std::string gDofDiagStr;                 // Lightweight per-frame DOF execution diagnostics
static int gDofPureFlags = 0;                   // bitmask: 1=rtx 2=aiToon 4=nonToon 8=alpha 16=interMove 32=play

// OpenGL GPU resources for CameraDofPass (zero CPU readback, full MSAA support)
static GLuint gDofCocProg = 0;
static GLint gDofCocLocDepth = -1;
static GLint gDofCocLocProjZ = -1;
static GLint gDofCocLocDofParams = -1;
static GLint gDofCocLocTexelSize = -1;
static GLuint gDofGatherProg = 0;
static GLint gDofLocColor = -1;
static GLint gDofLocDepth = -1;
static GLint gDofLocCoc = -1;
static GLint gDofLocProjZ = -1;
static GLint gDofLocDofParams = -1;
static GLint gDofLocBokehShape = -1;
static GLint gDofLocTexelSize = -1;
static GLuint gDofSrcFbo = 0;
static GLuint gDofSrcColorTex = 0;
static GLuint gDofSrcDepthTex = 0;
static uint32_t gDofSrcW = 0;
static uint32_t gDofSrcH = 0;
static GLint gDofSrcDepthFmt = 0;
static GLuint gDofCocFbo = 0;
static GLuint gDofCocTex = 0;
static uint32_t gDofCocW = 0;
static uint32_t gDofCocH = 0;

// Game-Engine Real-Time HDR Post-Processing (Bloom, Color Grading, Tone Mapping, Vignette, Chromatic Aberration, CAS Sharpen, Film Grain)
struct PostProcessParams {
    int enabled = 0;
    int bloomEnabled = 1;
    float bloomThreshold = 1.0f;
    float bloomSoftKnee = 0.5f;
    float bloomIntensity = 0.35f;
    float bloomRadius = 1.0f;
    float bloomTint[3] = { 1.0f, 1.0f, 1.0f };
    int colorEnabled = 1;
    int toneMapMode = 0;          // 0=Off, 1=ACES, 2=AgX, 3=Filmic
    float exposure = 0.0f;        // EV stops
    float contrast = 1.0f;
    float saturation = 1.0f;
    float temperature = 0.0f;     // -1..+1
    float tint = 0.0f;            // -1..+1
    float lift[3] = { 0.0f, 0.0f, 0.0f };
    float gamma[3] = { 1.0f, 1.0f, 1.0f };
    float gain[3] = { 1.0f, 1.0f, 1.0f };
    int vignetteEnabled = 0;
    float vignetteIntensity = 0.35f;
    float vignetteSmoothness = 0.5f;
    float vignetteRoundness = 1.0f;
    float vignetteColor[3] = { 0.0f, 0.0f, 0.0f };
    float chromaticAberration = 0.0f;
    float sharpen = 0.0f;
    float grainIntensity = 0.0f;
    float grainSize = 1.0f;
    int fogEnabled = 0;
    float fogDensity = 0.15f;
    float fogStart = 10.0f;
    float fogMaxOpacity = 0.85f;
    float fogHeight = 0.0f;
    float fogHeightFalloff = 0.0f;
    float fogColor[3] = { 0.62f, 0.76f, 0.94f };
    float fogAffectBackground = 0.0f;
};
static PostProcessParams gPostProcess;
static std::string gPostDiagStr;

static constexpr int kPostBloomMips = 5;
static GLuint gPostPrefilterProg = 0;
static GLint gPostPreLocTex = -1;
static GLint gPostPreLocTexel = -1;
static GLint gPostPreLocThresh = -1;
static GLuint gPostDownProg = 0;
static GLint gPostDownLocTex = -1;
static GLint gPostDownLocTexel = -1;
static GLuint gPostUpProg = 0;
static GLint gPostUpLocTex = -1;
static GLint gPostUpLocTexel = -1;
static GLint gPostUpLocRadius = -1;
static GLuint gPostFinalProg = 0;
static GLint gPostFinLocColor = -1;
static GLint gPostFinLocBloom = -1;
static GLint gPostFinLocDepth = -1;
static GLint gPostFinLocTexel = -1;
static GLint gPostFinLocBloomParams = -1; // xyz=tint*intensity, w=bloomActive
static GLint gPostFinLocColorParams = -1; // x=colorActive, y=toneMapMode, z=exposureMul, w=contrast
static GLint gPostFinLocSatTemp = -1;     // x=saturation, y=temperature, z=tint, w=0
static GLint gPostFinLocLift = -1;
static GLint gPostFinLocGamma = -1;
static GLint gPostFinLocGain = -1;
static GLint gPostFinLocVigParams = -1;   // x=vigActive, y=intensity, z=smoothness, w=roundness
static GLint gPostFinLocVigColor = -1;
static GLint gPostFinLocLensParams = -1;  // x=chromAb, y=sharpen, z=grainInt, w=grainSize
static GLint gPostFinLocTimeSeed = -1;
static GLint gPostFinLocFogParams0 = -1;  // x=fogActive, y=density, z=start, w=maxOpacity
static GLint gPostFinLocFogParams1 = -1;  // x=baseHeight, y=heightFalloff, z=0, w=0
static GLint gPostFinLocFogColor = -1;    // rgb=fogColor, a=affectBackground
static GLint gPostFinLocInvViewProj = -1;
static GLint gPostFinLocCamPos = -1;

static GLuint gPostSrcFbo = 0;
static GLuint gPostSrcColorTex = 0;
static GLuint gPostSrcDepthTex = 0;
static GLint gPostSrcDepthFmt = 0;
static uint32_t gPostSrcW = 0;
static uint32_t gPostSrcH = 0;
static GLuint gPostBloomFbo[kPostBloomMips] = {};
static GLuint gPostBloomTex[kPostBloomMips] = {};
static uint32_t gPostBloomW[kPostBloomMips] = {};
static uint32_t gPostBloomH[kPostBloomMips] = {};

static bool isPlaybackActive() {
    if (gRtxForcePlaybackMode >= 0) return gRtxForcePlaybackMode != 0;
    return MAnimControl::isPlaying();
}

static double getPrimaryDisplayHz() {
    static double sCachedHz = 60.0;
    static std::chrono::steady_clock::time_point sLastQuery = {};
    auto now = std::chrono::steady_clock::now();
    if (sLastQuery.time_since_epoch().count() > 0 &&
        std::chrono::duration<double>(now - sLastQuery).count() < 2.0) {
        return sCachedHz;
    }
    sLastQuery = now;
    DEVMODEW dm = {};
    dm.dmSize = sizeof(dm);
    if (EnumDisplaySettingsW(nullptr, ENUM_CURRENT_SETTINGS, &dm) && dm.dmDisplayFrequency >= 24u && dm.dmDisplayFrequency <= 500u) {
        sCachedHz = static_cast<double>(dm.dmDisplayFrequency);
    } else {
        sCachedHz = 60.0;
    }
    return sCachedHz;
}

static double getMayaPlaybackTargetFps() {
    MTime oneSec(1.0, MTime::kSeconds);
    double fps = oneSec.as(MTime::uiUnit());
    if (!std::isfinite(fps) || fps < 1.0 || fps > 240.0) return 24.0;
    return fps;
}

static void flushFgInteropHoldIfNeeded();

static uint32_t resolveDlssFgMultiplier(
    uint32_t uiMode,
    int maxSupportedMult,
    double realIntervalMs,
    double displayHz,
    double realRenderMs = 0.0
) {
    if (uiMode == 0u || maxSupportedMult < 2) return 1u;
    if (uiMode >= 2u) {
        return static_cast<uint32_t>(std::clamp<int>(static_cast<int>(uiMode), 2, maxSupportedMult));
    }
    // Mode 1 = Auto: choose multiplier to match monitor refresh rate with 12-frame hysteresis.
    // On heavy scenes slower than Maya's Real-Time frame period, cap Auto multiplier so paced
    // sub-frames multiply displayed smoothness without starving real timeline FPS!
    const double effIntervalMs = (realRenderMs > realIntervalMs) ? realRenderMs : realIntervalMs;
    const double realFps = (effIntervalMs > 1.0) ? (1000.0 / effIntervalMs) : 24.0;
    const double targetHz = std::clamp(displayHz, 60.0, 360.0);
    uint32_t desired = 1u;
    if (realFps < targetHz * 0.92) {
        int raw = static_cast<int>(std::floor(targetHz / std::max(realFps, 1.0) + 0.25));
        desired = static_cast<uint32_t>(std::clamp(raw, 2, maxSupportedMult));
    }
    if (desired >= 2u && realRenderMs > 1.0) {
        const double sceneFps = getMayaPlaybackTargetFps();
        const double pbSpeed = MAnimControl::playbackSpeed();
        const double targetPeriodMs = (pbSpeed > 1e-4)
            ? std::clamp(1000.0 / (sceneFps * pbSpeed), 16.0, 250.0)
            : 41.67;
        if (realRenderMs > targetPeriodMs * 0.90) {
            // Scene runs slower than Real-Time target -> cap Auto burst overhead to <= ~30% of real render time
            const double subDisplayMs = std::clamp(1000.0 / targetHz, 6.0, 12.0);
            const double budgetMs = std::clamp(realRenderMs * 0.30, 14.0, 32.0);
            const int heavyCap = std::clamp(static_cast<int>(std::floor(budgetMs / subDisplayMs)) + 1, 2, std::min(maxSupportedMult, 4));
            if (static_cast<int>(desired) > heavyCap) {
                desired = static_cast<uint32_t>(heavyCap);
            }
        }
    }
    if (gRtxPlaybackRealFrames <= 2u) {
        gRtxFgAutoCurMult = desired;
        gRtxFgAutoCandidateMult = desired;
        gRtxFgAutoCandidateFrames = 0u;
    } else if (desired == gRtxFgAutoCurMult) {
        gRtxFgAutoCandidateFrames = 0u;
    } else {
        if (desired == gRtxFgAutoCandidateMult) {
            ++gRtxFgAutoCandidateFrames;
        } else {
            gRtxFgAutoCandidateMult = desired;
            gRtxFgAutoCandidateFrames = 1u;
        }
        if (gRtxFgAutoCandidateFrames >= 12u) {
            gRtxFgAutoCurMult = desired;
            gRtxFgAutoCandidateFrames = 0u;
        }
    }
    if (gRtxFgAutoCurMult > static_cast<uint32_t>(maxSupportedMult)) {
        gRtxFgAutoCurMult = static_cast<uint32_t>(maxSupportedMult);
    }
    return gRtxFgAutoCurMult;
}

static bool computePlaybackFgDiscontinuity(double curTimelineVal, bool enteredPlayback, std::chrono::steady_clock::time_point tNow) {
    bool fgDiscontinuity = enteredPlayback;
    if (gRtxPlaybackRealFrames > 0u && gRtxLastPlaybackRealTick.time_since_epoch().count() > 0) {
        double dtMs = std::chrono::duration<double, std::milli>(tNow - gRtxLastPlaybackRealTick).count();
        if (dtMs > 2.0 && dtMs < 800.0) {
            gRtxPlaybackEmaIntervalMs = (gRtxPlaybackRealFrames == 1u)
                ? dtMs
                : (gRtxPlaybackEmaIntervalMs * 0.8 + dtMs * 0.2);
        }
    } else {
        gRtxPlaybackEmaIntervalMs = 1000.0 / getMayaPlaybackTargetFps();
    }
    gRtxLastPlaybackRealTick = tNow;
    if (gRtxHasPrevPlaybackTime) {
        const double fDelta = curTimelineVal - gRtxPrevPlaybackTime;
        const int curDir = (fDelta > 1e-4) ? 1 : ((fDelta < -1e-4) ? -1 : 0);
        const double sceneFps = getMayaPlaybackTargetFps();
        const double pbSpeed = MAnimControl::playbackSpeed();
        double maxNormalStep = 2.5;
        if (pbSpeed <= 1e-4) {
            const double byStep = std::fabs(MAnimControl::playbackBy());
            maxNormalStep = std::max(2.5, byStep * 1.5 + 0.5);
        } else {
            // In Real-Time playback, Maya legitimately skips frames (e.g. fDelta = 3..6) on heavy scenes!
            // Only treat direction reversals (loop wrap), duplicate frames, or true timeline seeks as discontinuities.
            const double expectedStep = sceneFps * pbSpeed * (std::clamp(gRtxPlaybackEmaIntervalMs, 16.0, 500.0) / 1000.0);
            maxNormalStep = std::max(12.0, expectedStep * 2.5 + 4.0);
        }
        if (curDir == 0 ||
            (gRtxPrevPlaybackDir != 0 && curDir != gRtxPrevPlaybackDir) ||
            std::fabs(fDelta) > maxNormalStep) {
            fgDiscontinuity = true;
        }
        if (curDir != 0) {
            gRtxPrevPlaybackDir = curDir;
        }
    }
    gRtxPrevPlaybackTime = curTimelineVal;
    gRtxHasPrevPlaybackTime = true;
    ++gRtxPlaybackRealFrames;
    gRtxPrevFramePlaying = true;
    gRtxCurrentFrameIsRealPlayback = true;
    return fgDiscontinuity;
}

static void computeFgBurstPacing(
    uint32_t genCount,
    size_t remainingCount,
    std::chrono::steady_clock::time_point frameStart
) {
    const double frameElapsedMs = std::chrono::duration<double, std::milli>(
        std::chrono::steady_clock::now() - frameStart
    ).count();
    const double sceneFps = getMayaPlaybackTargetFps();
    const double pbSpeed = MAnimControl::playbackSpeed();
    const bool playEveryFrame = (pbSpeed <= 1e-4);
    const double pacingFps = (!playEveryFrame) ? (sceneFps * pbSpeed) : 0.0;
    const double targetPeriodMs = (pacingFps > 1.0)
        ? std::clamp(1000.0 / pacingFps, 16.0, 250.0)
        : std::clamp(gRtxPlaybackEmaIntervalMs, 16.0, 250.0);
    const double totalBurst = static_cast<double>(genCount + 1u);
    const double idealStep = targetPeriodMs / totalBurst;
    const double remF = static_cast<double>(std::max<size_t>(remainingCount, 1u));
    const double deadlineMs = targetPeriodMs - 4.5;
    const double slack = playEveryFrame ? 0.0 : (deadlineMs - frameElapsedMs - 1.0);
    if (!playEveryFrame && deadlineMs > 6.0 && slack >= remF * 1.5) {
        gRtxFgBurst.burstDeadline = frameStart + std::chrono::microseconds(
            static_cast<int64_t>(deadlineMs * 1000.0));
        gRtxFgBurst.hasBurstDeadline = true;
        gRtxFgBurst.subIntervalMs = std::clamp(std::min(idealStep * 0.90, slack / remF), 1.5, 35.0);
    } else {
        // Heavy scene slower than Real-Time target or Play Every Frame:
        // Pace generated frames across a gentle display-refresh budget so every AI frame
        // actually scans out visibly on screen instead of collapsing into a 0ms burst!
        const double realCostMs = std::max(frameElapsedMs, gRtxPlaybackRealRenderMs);
        const double refreshMs = std::clamp(1000.0 / std::clamp(getPrimaryDisplayHz(), 60.0, 360.0), 5.0, 12.0);
        const double budgetMs = std::clamp(realCostMs * 0.28, 10.0, 28.0);
        gRtxFgBurst.hasBurstDeadline = false;
        gRtxFgBurst.subIntervalMs = std::clamp(std::min(refreshMs, budgetMs / remF), 4.0, 12.0);
    }
}

static void clearFgPlaybackState() {
    flushFgInteropHoldIfNeeded();
    gRtxFgBurst.clear();
    gRtxFgPresentingSubFrame = false;
    gRtxDlssFgActiveMult = 1u;
    gRtxPrevFramePlaying = false;
    gRtxHasPrevPlaybackTime = false;
    gRtxPrevPlaybackDir = 0;
    gRtxPlaybackRealRenderMs = 0.0;
    gRtxCurrentFrameIsRealPlayback = false;
    gRtxPlaybackRealFrames = 0u;
    gRtxFgAutoCandidateFrames = 0u;
    gRtxFgPresentedSubFrames = 0u;
    gRtxFgGeneratedTotal = 0u;
    gRtxFgDroppedSubFrames = 0u;
    gRtxEngine.resetFrameGen();
}
static bool gRtxOnlyArnoldPrimary = true;
static bool gRtxHandlesAiToon = true; // Render aiToon/layered/Lambert/surfaceShader directly in DX12 RTX!
static bool gRtxSelectionHighlight = true;
static bool gHasAiToonBuckets = false;
static GLuint gRtxGlProg = 0;
static GLuint gRtxGlVao = 0;
static GLuint gRtxBgGradProg = 0;
static GLuint gRtxGlVolFogProg = 0;
static GLint gRtxGlVolFogLocTex = -1;
static GLuint gRtxGlVolFogTex = 0;
static uint32_t gRtxGlVolFogW = 0;
static uint32_t gRtxGlVolFogH = 0;
static const uint16_t* gRtxVolFogPtr = nullptr;
static uint32_t gRtxVolFogW = 0;
static uint32_t gRtxVolFogH = 0;

// Real-time Atmospheric Volumetric Fog settings (ReaPencil UI override + Arnold auto-sync)
static int gRtxVolFogUiMode = 0;          // 0=Auto (Arnold aiAtmosphereVolume/aiFog), 1=On (Override), 2=Force Off
static float gRtxVolFogDensity = 0.025f;
static float gRtxVolFogAniso = 0.60f;
static float gRtxVolFogAtten = 0.005f;
static float gRtxVolFogColor[3] = {1.0f, 0.97f, 0.92f};
static float gRtxVolFogMaxDist = 2000.0f;
static uint32_t gRtxVolFogSamples = 4u;

struct VolFogResolved {
    uint32_t mode = 0u;        // 0=Off, 1=AtmosphereVolume, 2=HeightFog (aiFog)
    int statusCode = 0;        // 0=Off, 1=Arnold aiAtmosphereVolume, 2=Arnold aiFog, 3=ReaPencil Override
    float density = 0.0f;
    float aniso = 0.0f;
    float atten = 0.0f;
    float color[3] = {1.0f, 1.0f, 1.0f};
    float attenColor[3] = {1.0f, 1.0f, 1.0f};
    float maxDist = 250.0f;
    float height = 5.0f;
    float groundPt[3] = {0.0f, 0.0f, 0.0f};
    float groundN[3] = {0.0f, 1.0f, 0.0f};
    float affectCam = 1.0f;
    uint32_t samples = 4u;
};
static VolFogResolved gVolFogResolved;
static GLint gRtxGlLocColor = -1;
static GLint gRtxGlLocDepth = -1;
static GLint gRtxGlLocDepthTexel = -1;
static GLint gRtxGlLocDepthJitter = -1;
static GLint gRtxGlLocMixedDepth = -1;
static GLint gRtxGlLocAlphaFromDepth = -1;
static GLint gRtxGlLocReprojEnable = -1;
static GLint gRtxGlLocCurVP = -1;
static GLint gRtxGlLocCurInvVP = -1;
static GLint gRtxGlLocPrevVP = -1;
static GLint gRtxGlLocPrevInvVP = -1;
static GLint gRtxGlLocImagerLut = -1;
static GLint gRtxGlLocImagerEnable = -1;
static GLint gRtxGlLocImagerExposure = -1;
static GLint gRtxGlLocImagerParams = -1;
static GLuint gRtxGlColorTex = 0;
static GLuint gRtxGlDepthTex = 0;
static GLuint gRtxGlImagerLutTex = 0;
static GLuint gRtxActiveColorTex = 0;
static GLuint gRtxActiveDepthTex = 0;
static GLuint gRtxActiveVolTex = 0;
static bool gRtxActiveVolIsInterop = false;
static bool gRtxLastFrameZeroCopy = false;

// Zero-Copy DX12 <-> OpenGL External Memory & Timeline Fence Manager
// Keeps a 2-slot GL imported texture cache per target (so 50% <-> 100% orbit toggles with ZERO re-imports!)
struct GlInteropTexSlot {
    GLuint memObj = 0;
    GLuint tex = 0;
    uint64_t generation = 0;
    uint32_t width = 0;
    uint32_t height = 0;
};

struct GlRtxInteropState {
    static constexpr GLuint kMaxSyncTexs = 8u;
    GlInteropTexSlot colorSlots[2] = {};
    GlInteropTexSlot depthSlots[2] = {};
    GlInteropTexSlot volSlots[2] = {};
    GlInteropTexSlot fgExtColorSlot = {};
    GlInteropTexSlot fgExtDepthSlot = {};
    GlInteropTexSlot fgGenSlots[reatoon_rtx::kRtxFgMaxGenFrames] = {};
    int colorNext = 0;
    int depthNext = 0;
    int volNext = 0;
    GLuint sem = 0;
    uint64_t semGen = 0;
    uint64_t pendingGlSignalVal = 0;
    GLuint pendingTexs[kMaxSyncTexs] = {};
    GLuint pendingNumTexs = 0;
    uint64_t fgLastDxDoneVal = 0;
    GLuint fgHoldTexs[kMaxSyncTexs] = {};
    GLuint fgHoldNumTexs = 0;
    bool envChecked = false;
    bool envEnabled = true;
    bool disabled = false;
    std::string failReason;

    bool isEnvEnabled() {
        if (!envChecked) {
            envChecked = true;
            char buf[16] = {};
            DWORD n = GetEnvironmentVariableA("REAPENCIL_RTX_ZERO_COPY", buf, sizeof(buf));
            if (n > 0 && (buf[0] == '0' || buf[0] == 'f' || buf[0] == 'F' || buf[0] == 'n' || buf[0] == 'N')) {
                envEnabled = false;
            } else {
                envEnabled = true;
            }
        }
        return envEnabled;
    }

    bool isAvailable() {
        return isEnvEnabled() && !disabled && gGl.hasDx12Interop && gRtxEngine.isZeroCopyInteropSupported();
    }

    void releaseSlot(GlInteropTexSlot& s) {
        const bool hasCtx = (wglGetCurrentContext() != nullptr);
        if (s.tex) {
            if (hasCtx) glDeleteTextures(1, &s.tex);
            s.tex = 0;
        }
        if (s.memObj) {
            if (hasCtx && gGl.deleteMemoryObjectsEXT) gGl.deleteMemoryObjectsEXT(1, &s.memObj);
            s.memObj = 0;
        }
        s.generation = 0;
        s.width = 0;
        s.height = 0;
    }

    GLuint importSlotInternal(GlInteropTexSlot& s, const reatoon_rtx::RtxSharedTexExport& exp, GLenum internalFormat, bool& outFailFlag) {
        if (disabled || outFailFlag || !gGl.hasDx12Interop || !exp.ntHandle || exp.allocBytes == 0 || exp.width == 0 || exp.height == 0 || exp.generation == 0) {
            return 0u;
        }
        if (s.generation == exp.generation && s.tex != 0u) {
            return s.tex;
        }
        releaseSlot(s);

        while (glGetError() != GL_NO_ERROR) {}
        gGl.createMemoryObjectsEXT(1, &s.memObj);
        if (!s.memObj) {
            outFailFlag = true;
            failReason = "createMemoryObjectsEXT";
            return 0u;
        }
        GLint dedicated = GL_TRUE;
        gGl.memoryObjectParameterivEXT(s.memObj, GL_DEDICATED_MEMORY_OBJECT_EXT, &dedicated);
        gGl.importMemoryWin32HandleEXT(s.memObj, static_cast<GLuint64RP>(exp.allocBytes), GL_HANDLE_TYPE_D3D12_RESOURCE_EXT, exp.ntHandle);
        GLenum err = glGetError();
        if (err != GL_NO_ERROR) {
            char eb[64];
            std::snprintf(eb, sizeof(eb), "importMemoryWin32=0x%X", static_cast<unsigned>(err));
            failReason = eb;
            releaseSlot(s);
            outFailFlag = true;
            return 0u;
        }

        GLint prevTex = 0;
        glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex);
        glGenTextures(1, &s.tex);
        glBindTexture(GL_TEXTURE_2D, s.tex);
        gGl.texStorageMem2DEXT(
            GL_TEXTURE_2D, 1, internalFormat,
            static_cast<GLsizei>(exp.width), static_cast<GLsizei>(exp.height),
            s.memObj, 0ull
        );
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
        glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex));

        err = glGetError();
        if (err != GL_NO_ERROR) {
            char eb[64];
            std::snprintf(eb, sizeof(eb), "texStorageMem2D=0x%X", static_cast<unsigned>(err));
            failReason = eb;
            releaseSlot(s);
            outFailFlag = true;
            return 0u;
        }
        s.generation = exp.generation;
        s.width = exp.width;
        s.height = exp.height;
        return s.tex;
    }

    GLuint importOrGetTex(GlInteropTexSlot slots[2], int& nextSlot, const reatoon_rtx::RtxSharedTexExport& exp, GLenum internalFormat) {
        if (disabled || !gGl.hasDx12Interop || !exp.ntHandle || exp.allocBytes == 0 || exp.width == 0 || exp.height == 0 || exp.generation == 0) {
            return 0u;
        }
        for (int i = 0; i < 2; ++i) {
            if (slots[i].generation == exp.generation && slots[i].tex != 0u) {
                return slots[i].tex;
            }
        }
        GlInteropTexSlot& s = slots[nextSlot];
        nextSlot ^= 1;
        return importSlotInternal(s, exp, internalFormat, disabled);
    }

    GLuint importOrGetSem(void* fenceNtHandle, uint64_t fenceGen) {
        if (disabled || !gGl.hasDx12Interop || !fenceNtHandle || fenceGen == 0) return 0u;
        if (sem != 0u && semGen == fenceGen) return sem;
        if (sem != 0u) {
            gGl.deleteSemaphoresEXT(1, &sem);
            sem = 0u;
            semGen = 0;
        }
        while (glGetError() != GL_NO_ERROR) {}
        gGl.genSemaphoresEXT(1, &sem);
        if (!sem) {
            disabled = true;
            failReason = "genSemaphoresEXT";
            return 0u;
        }
        gGl.importSemaphoreWin32HandleEXT(sem, GL_HANDLE_TYPE_D3D12_FENCE_EXT, fenceNtHandle);
        GLenum err = glGetError();
        if (err != GL_NO_ERROR) {
            char eb[64];
            std::snprintf(eb, sizeof(eb), "importSemWin32=0x%X", static_cast<unsigned>(err));
            failReason = eb;
            gGl.deleteSemaphoresEXT(1, &sem);
            sem = 0u;
            semGen = 0;
            disabled = true;
            return 0u;
        }
        semGen = fenceGen;
        return sem;
    }

    bool waitDx12(uint64_t dxDoneVal, const GLuint* texs, GLuint numTexs) {
        if (!sem || dxDoneVal == 0ull || !gGl.hasDx12Interop || numTexs == 0u || !wglGetCurrentContext()) return false;
        const GLuint n = std::min(numTexs, kMaxSyncTexs);
        GLuint64RP v = static_cast<GLuint64RP>(dxDoneVal);
        gGl.semaphoreParameterui64vEXT(sem, GL_D3D12_FENCE_VALUE_EXT, &v);
        GLenum layouts[kMaxSyncTexs];
        for (GLuint i = 0u; i < n; ++i) layouts[i] = GL_LAYOUT_GENERAL_EXT;
        gGl.waitSemaphoreEXT(sem, 0u, nullptr, n, texs, layouts);
        return true;
    }

    void signalGlDone(uint64_t glDoneVal, const GLuint* texs, GLuint numTexs) {
        if (!sem || glDoneVal == 0ull || !gGl.hasDx12Interop || numTexs == 0u || !wglGetCurrentContext()) return;
        const GLuint n = std::min(numTexs, kMaxSyncTexs);
        GLuint64RP v = static_cast<GLuint64RP>(glDoneVal);
        gGl.semaphoreParameterui64vEXT(sem, GL_D3D12_FENCE_VALUE_EXT, &v);
        GLenum layouts[kMaxSyncTexs];
        for (GLuint i = 0u; i < n; ++i) layouts[i] = GL_LAYOUT_GENERAL_EXT;
        gGl.signalSemaphoreEXT(sem, 0u, nullptr, n, texs, layouts);
        glFlush();
        gRtxEngine.markInteropGlSignaled(glDoneVal);
    }

    void setPendingSignal(uint64_t glDoneVal, const GLuint* texs, GLuint numTexs) {
        pendingGlSignalVal = glDoneVal;
        pendingNumTexs = std::min(numTexs, kMaxSyncTexs);
        for (GLuint i = 0u; i < pendingNumTexs; ++i) pendingTexs[i] = texs[i];
    }

    void flushPendingSignal() {
        if (pendingGlSignalVal != 0ull) {
            uint64_t val = pendingGlSignalVal;
            GLuint n = pendingNumTexs;
            GLuint tx[kMaxSyncTexs] = {};
            for (GLuint i = 0u; i < n; ++i) tx[i] = pendingTexs[i];
            pendingGlSignalVal = 0ull;
            pendingNumTexs = 0u;
            signalGlDone(val, tx, n);
        }
    }

    void setFgHold(const GLuint* texs, GLuint numTexs) {
        fgHoldNumTexs = std::min(numTexs, kMaxSyncTexs);
        for (GLuint i = 0u; i < fgHoldNumTexs; ++i) fgHoldTexs[i] = texs[i];
    }

    void flushFgHoldSignal() {
        if (fgHoldNumTexs > 0u) {
            if (wglGetCurrentContext() == nullptr) {
                // Keep held until the next active OpenGL frame so GL-done is never silently dropped!
                return;
            }
            GLuint n = fgHoldNumTexs;
            GLuint tx[kMaxSyncTexs] = {};
            for (GLuint i = 0u; i < n; ++i) tx[i] = fgHoldTexs[i];
            fgHoldNumTexs = 0u;
            uint64_t val = gRtxEngine.reserveInteropFenceValue();
            if (val != 0ull) {
                signalGlDone(val, tx, n);
            }
        }
    }

    void releaseGl() {
        const bool hasCtx = (wglGetCurrentContext() != nullptr);
        if (hasCtx) {
            flushPendingSignal();
            flushFgHoldSignal();
        } else {
            pendingGlSignalVal = 0ull;
            pendingNumTexs = 0u;
            fgHoldNumTexs = 0u;
        }
        fgLastDxDoneVal = 0ull;
        for (int i = 0; i < 2; ++i) {
            releaseSlot(colorSlots[i]);
            releaseSlot(depthSlots[i]);
            releaseSlot(volSlots[i]);
        }
        releaseSlot(fgExtColorSlot);
        releaseSlot(fgExtDepthSlot);
        for (uint32_t i = 0; i < reatoon_rtx::kRtxFgMaxGenFrames; ++i) {
            releaseSlot(fgGenSlots[i]);
        }
        colorNext = depthNext = volNext = 0;
        if (sem) {
            if (hasCtx && gGl.deleteSemaphoresEXT) {
                gGl.deleteSemaphoresEXT(1, &sem);
            }
            sem = 0u;
        }
        semGen = 0;
        pendingGlSignalVal = 0ull;
        pendingNumTexs = 0u;
        fgHoldNumTexs = 0u;
    }

    std::string statusString() {
        if (!isEnvEnabled()) return "disabled_env";
        if (disabled) return std::string("disabled_err:") + failReason;
        if (!gGl.loaded) return "gl_not_loaded";
        if (!gGl.hasDx12Interop) return "unsupported_gl";
        if (!gRtxEngine.isAvailable()) return "dx12_not_init";
        if (!gRtxEngine.isZeroCopyInteropSupported()) return "unsupported_dx12";
        return gRtxLastFrameZeroCopy ? "active" : "ready";
    }
};
static GlRtxInteropState gGlInterop;
static void flushFgInteropHoldIfNeeded() {
    gGlInterop.flushFgHoldSignal();
}
static bool gRtxImagerEnabled = false;
static float gRtxImagerExposureMul = 1.0f;
static float gRtxImagerSat = 1.0f;
static float gRtxImagerContrast = 1.0f;
static float gRtxImagerPivot = 0.18f;
static float gRtxImagerLut[256 * 3] = {};
static bool gRtxImagerLutDirty = false;
static bool gRtxPrevFrameFastMotion = false;
static bool gRtxPrevCamVpValid = false;
static float gRtxPrevCamVp[16] = {};
static std::chrono::steady_clock::time_point gRtxLastCamMoveTime = {};
static uint32_t gRtxGlColorW = 0;
static uint32_t gRtxGlColorH = 0;
static uint32_t gRtxGlDepthW = 0;
static uint32_t gRtxGlDepthH = 0;
static float gRtxGlDepthJitter[2] = { 0.0f, 0.0f };
static bool gRtxGlValid = false;
static float gRtxGlViewProj[16] = {};
static float gRtxGlInvViewProj[16] = {};
static uint64_t gRtxGlSceneGen = 0;
static uint32_t gRtxGlDisplayW = 0;
static uint32_t gRtxGlDisplayH = 0;
static bool gRtxGlDlssActive = false;
static double gRtxLastSyncRenderMs = 0.0;
static bool gRtxLastFrameReprojected = false;
static std::vector<uint16_t> gRtxAsyncVolFogHold;

// Dedicated non-blocking background DX12 RTX worker for Hybrid 120fps Async 3D Depth Reprojection.
// Guarantees zero DX12 races: main thread calls waitIdle() before any scene/material/BVH mutation.
struct RtxAsyncJob {
    reatoon_rtx::RtxFrameParams fp = {};
    std::vector<reatoon_rtx::RtxLight> lights;
    std::vector<reatoon_rtx::RtxLightBlocker> blockers;
    std::vector<reatoon_rtx::RtxMeshLightTri> meshLightTris;
    uint32_t vw = 0, vh = 0, rw = 0, rh = 0;
    bool dlssActive = false;
    uint64_t sceneGen = 0;
};

struct RtxAsyncCompleted {
    std::vector<uint16_t> colorRgba16f;
    std::vector<float> depth32f;
    std::vector<uint16_t> volFogRgba16f;
    uint32_t colorW = 0, colorH = 0, depthW = 0, depthH = 0, volW = 0, volH = 0;
    uint32_t displayW = 0, displayH = 0;
    float depthJitterX = 0.0f, depthJitterY = 0.0f;
    float viewProj[16] = {};
    float invViewProj[16] = {};
    bool dlssActive = false;
    uint64_t sceneGen = 0;
    double renderMs = 0.0;
};

class RtxAsyncRunner {
public:
    void ensureStarted() {
        std::lock_guard<std::mutex> lk(m_mtx);
        if (m_started) return;
        m_stop = false;
        m_started = true;
        m_thread = std::thread([this]() { workerLoop(); });
    }

    void submitLatest(RtxAsyncJob&& job) {
        ensureStarted();
        {
            std::lock_guard<std::mutex> lk(m_mtx);
            m_pending = std::move(job);
            m_hasPending = true;
        }
        m_cv.notify_one();
    }

    bool tryConsumeCompleted(RtxAsyncCompleted& out) {
        std::lock_guard<std::mutex> lk(m_mtx);
        if (!m_hasCompleted) return false;
        out = std::move(m_completed);
        m_hasCompleted = false;
        return true;
    }

    bool isBusy() {
        std::lock_guard<std::mutex> lk(m_mtx);
        return m_busy || m_hasPending;
    }

    bool hasCompleted() {
        std::lock_guard<std::mutex> lk(m_mtx);
        return m_hasCompleted;
    }

    void discardCompleted() {
        std::lock_guard<std::mutex> lk(m_mtx);
        m_hasCompleted = false;
    }

    void waitIdle() {
        std::unique_lock<std::mutex> lk(m_mtx);
        m_hasPending = false;
        m_cvIdle.wait(lk, [this]() { return !m_busy; });
    }

    void shutdown() {
        {
            std::lock_guard<std::mutex> lk(m_mtx);
            if (!m_started) return;
            m_hasPending = false;
            m_hasCompleted = false;
            m_stop = true;
        }
        m_cv.notify_one();
        if (m_thread.joinable()) m_thread.join();
        m_started = false;
    }

private:
    void workerLoop() {
        while (true) {
            RtxAsyncJob job;
            {
                std::unique_lock<std::mutex> lk(m_mtx);
                m_cv.wait(lk, [this]() { return m_stop || m_hasPending; });
                if (m_stop) break;
                job = std::move(m_pending);
                m_hasPending = false;
                m_busy = true;
            }

            if (job.fp.lightBlockerCount > 0u && !job.blockers.empty()) {
                gRtxEngine.uploadLightBlockers(job.blockers.data(), job.fp.lightBlockerCount);
            }
            gRtxEngine.uploadMeshLightTris(job.meshLightTris.data(), static_cast<uint32_t>(job.meshLightTris.size()));
            const uint16_t* rgba16f = nullptr;
            const float* depth32f = nullptr;
            const uint16_t* volPtr = nullptr;
            uint32_t outCW = 0, outCH = 0, outDW = 0, outDH = 0, outVW = 0, outVH = 0;
            auto t0 = std::chrono::steady_clock::now();
            bool ok = gRtxEngine.renderFrame(
                job.fp, job.lights,
                job.vw, job.vh,
                job.rw, job.rh,
                rgba16f, outCW, outCH,
                depth32f, outDW, outDH,
                &volPtr, &outVW, &outVH
            );
            double ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();

            RtxAsyncCompleted done;
            if (ok && rgba16f && depth32f && outCW > 0 && outCH > 0 && outDW > 0 && outDH > 0) {
                const size_t cElems = static_cast<size_t>(outCW) * outCH * 4u;
                const size_t dElems = static_cast<size_t>(outDW) * outDH;
                done.colorRgba16f.resize(cElems);
                std::memcpy(done.colorRgba16f.data(), rgba16f, cElems * sizeof(uint16_t));
                done.depth32f.resize(dElems);
                std::memcpy(done.depth32f.data(), depth32f, dElems * sizeof(float));
                if (volPtr && outVW > 0 && outVH > 0) {
                    const size_t vElems = static_cast<size_t>(outVW) * outVH * 4u;
                    done.volFogRgba16f.resize(vElems);
                    std::memcpy(done.volFogRgba16f.data(), volPtr, vElems * sizeof(uint16_t));
                    done.volW = outVW;
                    done.volH = outVH;
                }
                done.colorW = outCW; done.colorH = outCH;
                done.depthW = outDW; done.depthH = outDH;
                done.displayW = job.vw; done.displayH = job.vh;
                gRtxEngine.getCompDepthJitter(done.depthJitterX, done.depthJitterY);
                std::memcpy(done.viewProj, job.fp.viewProj, sizeof(done.viewProj));
                std::memcpy(done.invViewProj, job.fp.invViewProj, sizeof(done.invViewProj));
                done.dlssActive = job.dlssActive;
                done.sceneGen = job.sceneGen;
                done.renderMs = ms;
            }

            {
                std::lock_guard<std::mutex> lk(m_mtx);
                if (ok && done.colorW > 0) {
                    m_completed = std::move(done);
                    m_hasCompleted = true;
                }
                m_busy = false;
            }
            m_cvIdle.notify_all();
        }
    }

    std::mutex m_mtx;
    std::condition_variable m_cv;
    std::condition_variable m_cvIdle;
    std::thread m_thread;
    bool m_started = false;
    bool m_stop = false;
    bool m_busy = false;
    bool m_hasPending = false;
    bool m_hasCompleted = false;
    RtxAsyncJob m_pending;
    RtxAsyncCompleted m_completed;
};

static RtxAsyncRunner gRtxAsync;
static GLuint gRtxSelWireProg = 0;
static GLuint gFastOvVao = 0;
static GLuint gFastOvVbo = 0;
static MObjectHandle gSetupActiveCamObj;
static double gFastGridSize = 12.0;
static double gFastGridSpacing = 5.0;
static int gFastGridDivisions = 5;
static bool gFastGridParamsCached = false;
static unsigned gFastGridCacheFrame = 0;
struct RtxSelWireVolEdge {
    uint32_t a = 0;
    uint32_t b = 0;
    int32_t f0 = -1;
    int32_t f1 = -1; // -1 = boundary, -2 = non-manifold
};
struct RtxSelWireMeshGpu {
    GLuint vao = 0;
    GLuint vbo = 0;
    GLuint ebo = 0;
    uint32_t numPts = 0;
    uint32_t numPolys = 0;
    uint32_t indexCount = 0;
    uint64_t objVertHash = 0;
    unsigned lastUsedFrame = 0;
    bool isVolumeMode = false;
    std::vector<RtxSelWireVolEdge> volEdges;
    std::vector<int> volPolyCounts;
    std::vector<int> volPolyVerts;
    std::vector<float> volFaceNormals;
    std::vector<float> volFaceCenters;
};
static std::unordered_map<unsigned long long, RtxSelWireMeshGpu> gRtxSelWireCache;
static std::string gRtxPerfLog;
static unsigned gMaterialRevision = 0;
static unsigned gRtxUploadedMatRev = ~0u;
static int gEditBucketIdx = -1;
static std::vector<std::pair<int, bool>> gEditedBucketPrevOpaque;

struct RtxBaseStaticRecord {
    unsigned long long key = 0ull;
    uint32_t groupSlot = 0u; // 0=both, 1=shadowOnly, 2=primaryOnly
    bool opaque = true;
    uint32_t localTriStart = 0u;
    uint32_t globalFirstTri = 0u;
    uint32_t triCount = 0u;
    uint32_t localVertStart = 0u;
    uint32_t globalVertStart = 0u;
    uint32_t vertCount = 0u;
    int fullBucket = -1;
    bool isPartial = false;
    uint64_t poseHash = 0ull;
    uint64_t uvHash = 0ull;
    uint8_t visBits = 0u;
    uint32_t objId = 0u;
};
static std::unordered_map<unsigned long long, RtxBaseStaticRecord> gRtxBaseStaticMeshes;
static std::unordered_set<unsigned long long> gRtxBaseDynKeys;
static bool gRtxHasBaseLayout = false;
static unsigned gRtxBaseNonToonCount = 0u;
static uint64_t gRtxBaseNonToonHash = 0ull;
static uint64_t gRtxBaseProxyInstHash = 0ull;
static std::unordered_map<unsigned long long, uint64_t> gRtxOverlayPoseHashes;
static MObjectHandle gArnoldOptsHandle;
static bool gArnoldOptsResolved = false;

// Maya Light Linking (MLightLinks) -> GPU 256-bit per-object bitmask table
static constexpr uint32_t kMaxRtxLightLinkObjs = 32768u;
static constexpr uint32_t kRtxLightLinkWordsPerObj = 8u; // 8 * 32 = 256 lights
static std::vector<MDagPath> gRtxLightLinkObjPaths; // slot 0 = default/fallback; 1..N = scene meshes
static std::unordered_map<std::string, uint32_t> gRtxLightLinkPathToId;
static std::vector<uint32_t> gRtxLightLinkMasks;
static uint32_t gRtxLightLinkActiveObjCount = 0u;
static uint64_t gRtxLightLinkHash = 0ull;
static uint64_t gRtxLightLinkLightsHash = 0ull;
static unsigned gRtxLightLinkLastFrame = ~0u;
static unsigned gRtxLightLinkLastRev = ~0u;
static unsigned gRtxLightLinkLastGeomGen = ~0u;
static uint32_t gRtxLightLinkLastObjCount = 0u;

static uint32_t registerRtxLightLinkObj(const MDagPath& dp) {
    if (gRtxLightLinkObjPaths.empty()) {
        gRtxLightLinkObjPaths.emplace_back(); // slot 0 = fallback/instances
    }
    if (!dp.isValid()) return 0u;
    std::string fp = dp.fullPathName().asChar();
    auto it = gRtxLightLinkPathToId.find(fp);
    if (it != gRtxLightLinkPathToId.end()) return it->second;
    if (gRtxLightLinkObjPaths.size() >= kMaxRtxLightLinkObjs) return 0u;
    uint32_t id = static_cast<uint32_t>(gRtxLightLinkObjPaths.size());
    gRtxLightLinkObjPaths.push_back(dp);
    gRtxLightLinkPathToId.emplace(std::move(fp), id);
    return id;
}

static void resetRtxLightLinkObjs() {
    gRtxLightLinkObjPaths.clear();
    gRtxLightLinkObjPaths.emplace_back(); // slot 0 = fallback
    gRtxLightLinkPathToId.clear();
    gRtxLightLinkLastObjCount = 0u;
    gRtxLightLinkLastFrame = ~0u;
    gRtxLightLinkHash = 0ull;
    gRtxLightLinkActiveObjCount = 0u;
}

static uint64_t gRtxLightLinkLinkerHash = 0ull;

// Fast O(1) check of Maya's lightLinker node(s) before invoking slow O(N_meshes * N_lights) MLightLinks:
// 99% of scenes only have defaultLightSet -> defaultObjectSet and zero ignore entries.
static bool checkMayaHasCustomLightLinking(uint64_t& outLinkerHash) {
    uint64_t h = 1469598103934665603ULL;
    bool hasCustom = false;
    MStatus st;
    MItDependencyNodes it(MFn::kLightLink, &st);
    for (; st && !it.isDone(); it.next()) {
        MFnDependencyNode fn(it.thisNode(), &st);
        if (!st) continue;
        MPlug ignPlug = fn.findPlug("ignore", true, &st);
        if (st && ignPlug.isArray()) {
            unsigned nIgn = ignPlug.numElements();
            for (unsigned i = 0; i < nIgn; ++i) {
                MPlug el = ignPlug.elementByPhysicalIndex(i, &st);
                if (!st || el.numChildren() < 2) continue;
                MPlugArray c0, c1;
                bool b0 = el.child(0).connectedTo(c0, true, false) && c0.length() > 0;
                bool b1 = el.child(1).connectedTo(c1, true, false) && c1.length() > 0;
                if (b0 && b1) {
                    hasCustom = true;
                    h ^= (static_cast<uint64_t>(i + 1u) * 0x9e3779b97f4a7c15ULL);
                    h *= 1099511628211ULL;
                }
            }
        }
        MPlug lnkPlug = fn.findPlug("link", true, &st);
        if (st && lnkPlug.isArray()) {
            unsigned nLnk = lnkPlug.numElements();
            for (unsigned i = 0; i < nLnk; ++i) {
                MPlug el = lnkPlug.elementByPhysicalIndex(i, &st);
                if (!st || el.numChildren() < 2) continue;
                MPlugArray c0, c1;
                bool b0 = el.child(0).connectedTo(c0, true, false) && c0.length() > 0;
                bool b1 = el.child(1).connectedTo(c1, true, false) && c1.length() > 0;
                if (!b0 || !b1) continue;
                MFnDependencyNode n0(c0[0].node());
                MFnDependencyNode n1(c1[0].node());
                MString s0 = n0.name();
                MString s1 = n1.name();
                if (!(s0 == "defaultLightSet" && s1 == "defaultObjectSet")) {
                    hasCustom = true;
                }
                const char* p0 = s0.asChar();
                const char* p1 = s1.asChar();
                for (; *p0; ++p0) { h ^= static_cast<unsigned char>(*p0); h *= 1099511628211ULL; }
                h ^= 0xFFu;
                for (; *p1; ++p1) { h ^= static_cast<unsigned char>(*p1); h *= 1099511628211ULL; }
            }
        }
    }
    if (!hasCustom && gPbrLightCount > 0) {
        MSelectionList dlsSel;
        if (dlsSel.add("defaultLightSet") == MS::kSuccess && dlsSel.length() > 0) {
            MObject dlsObj;
            if (dlsSel.getDependNode(0, dlsObj) == MS::kSuccess) {
                MFnSet fnSet(dlsObj, &st);
                if (st) {
                    MSelectionList members;
                    if (fnSet.getMembers(members, false) == MS::kSuccess) {
                        for (int li = 0; li < gPbrLightCount; ++li) {
                            const MDagPath& lp = gPbrLights[li].dagPath;
                            if (!lp.isValid()) continue;
                            MDagPath par = lp;
                            bool hasPar = (par.pop() == MS::kSuccess && par.isValid());
                            if (!members.hasItem(lp) && (!hasPar || !members.hasItem(par))) {
                                hasCustom = true;
                                h ^= (static_cast<uint64_t>(li + 17u) * 0xbf58476d1ce4e5b9ULL);
                                break;
                            }
                        }
                    }
                }
            }
        }
    }
    outLinkerHash = h;
    return hasCustom;
}

static bool isLegacyMeshLightNode(const MObject& node);

static void updateRtxLightLinkMasks() {
    const uint32_t objCount = static_cast<uint32_t>(std::min<size_t>(gRtxLightLinkObjPaths.size(), kMaxRtxLightLinkObjs));
    if (objCount <= 1u || gPbrLightCount <= 0) {
        if (gRtxLightLinkActiveObjCount != 0u) {
            gRtxLightLinkActiveObjCount = 0u;
            gRtxLightLinkHash = 0ull;
            gRtxEngine.resetSamplesOnly();
        }
        return;
    }
    if (isPlaybackActive()) return;

    uint64_t curLightsHash = static_cast<uint64_t>(gPbrLightCount) * 0x9e3779b97f4a7c15ULL;
    for (int li = 0; li < gPbrLightCount; ++li) {
        if (gPbrLights[li].dagPath.isValid()) {
            const char* s = gPbrLights[li].dagPath.fullPathName().asChar();
            uint64_t h = 1469598103934665603ULL;
            for (; *s; ++s) { h ^= static_cast<unsigned char>(*s); h *= 1099511628211ULL; }
            curLightsHash ^= h + 0x9e3779b97f4a7c15ULL + (curLightsHash << 6) + (curLightsHash >> 2);
        }
    }

    bool needCheck = (curLightsHash != gRtxLightLinkLightsHash)
                  || (objCount != gRtxLightLinkLastObjCount)
                  || (gBucketRevision != gRtxLightLinkLastRev)
                  || ((gFrameCounter - gRtxLightLinkLastFrame) >= 90u);
    if (!needCheck) return;

    uint64_t curLinkerHash = 0ull;
    bool hasCustomLinks = checkMayaHasCustomLightLinking(curLinkerHash);
    if (!hasCustomLinks) {
        gRtxLightLinkLightsHash = curLightsHash;
        gRtxLightLinkLastObjCount = objCount;
        gRtxLightLinkLastRev = gBucketRevision;
        gRtxLightLinkLastGeomGen = gSceneGeomGeneration;
        gRtxLightLinkLastFrame = gFrameCounter;
        gRtxLightLinkLinkerHash = curLinkerHash;
        if (gRtxLightLinkActiveObjCount != 0u) {
            gRtxAsync.waitIdle();
            gRtxLightLinkActiveObjCount = 0u;
            gRtxLightLinkHash = 0ull;
            gRtxEngine.resetSamplesOnly();
        }
        return;
    }

    bool needFullRebuild = (curLightsHash != gRtxLightLinkLightsHash)
                        || (objCount != gRtxLightLinkLastObjCount)
                        || (gBucketRevision != gRtxLightLinkLastRev)
                        || (curLinkerHash != gRtxLightLinkLinkerHash);
    gRtxLightLinkLastFrame = gFrameCounter;
    if (!needFullRebuild) return;

    gRtxLightLinkLightsHash = curLightsHash;
    gRtxLightLinkLastObjCount = objCount;
    gRtxLightLinkLastRev = gBucketRevision;
    gRtxLightLinkLastGeomGen = gSceneGeomGeneration;
    gRtxLightLinkLinkerHash = curLinkerHash;

    MLightLinks ll;
    if (!ll.parseLinks(MObject::kNullObj, false, nullptr, true, false)) {
        gRtxLightLinkActiveObjCount = 0u;
        return;
    }

    std::unordered_map<std::string, int> lightPathToIdx;
    lightPathToIdx.reserve(static_cast<size_t>(gPbrLightCount) * 2u);
    for (int li = 0; li < gPbrLightCount; ++li) {
        if (!gPbrLights[li].dagPath.isValid()) continue;
        lightPathToIdx[gPbrLights[li].dagPath.fullPathName().asChar()] = li;
        MDagPath par = gPbrLights[li].dagPath;
        if (par.pop() == MS::kSuccess && par.isValid()) {
            lightPathToIdx[par.fullPathName().asChar()] = li;
        }
    }

    uint32_t fullMask[kRtxLightLinkWordsPerObj] = {};
    uint32_t legacyMeshLightMask[kRtxLightLinkWordsPerObj] = {};
    for (int li = 0; li < gPbrLightCount; ++li) {
        const uint32_t word = static_cast<uint32_t>(li) >> 5u;
        const uint32_t bit = 1u << (static_cast<uint32_t>(li) & 31u);
        fullMask[word] |= bit;
        if (gPbrLights[li].type == 4 && gPbrLights[li].dagPath.isValid() && isLegacyMeshLightNode(gPbrLights[li].dagPath.node())) {
            legacyMeshLightMask[word] |= bit;
        }
    }

    // Slot 0 (fallback for proxies/instances): lights in defaultLightSet (or all lights if set missing)
    uint32_t defaultSlot0[kRtxLightLinkWordsPerObj] = {};
    bool gotDefaultSet = false;
    {
        MSelectionList dlsSel;
        if (dlsSel.add("defaultLightSet") == MS::kSuccess && dlsSel.length() > 0) {
            MObject dlsObj;
            if (dlsSel.getDependNode(0, dlsObj) == MS::kSuccess) {
                MStatus st;
                MFnSet fnSet(dlsObj, &st);
                if (st) {
                    MSelectionList members;
                    if (fnSet.getMembers(members, false) == MS::kSuccess) {
                        gotDefaultSet = true;
                        for (unsigned mi = 0; mi < members.length(); ++mi) {
                            MDagPath mp;
                            if (members.getDagPath(mi, mp) == MS::kSuccess && mp.isValid()) {
                                auto it = lightPathToIdx.find(mp.fullPathName().asChar());
                                if (it != lightPathToIdx.end()) {
                                    int li = it->second;
                                    defaultSlot0[static_cast<uint32_t>(li) >> 5u] |= (1u << (static_cast<uint32_t>(li) & 31u));
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    if (!gotDefaultSet) {
        std::memcpy(defaultSlot0, fullMask, sizeof(fullMask));
    } else {
        for (uint32_t w = 0; w < kRtxLightLinkWordsPerObj; ++w) {
            defaultSlot0[w] |= legacyMeshLightMask[w];
        }
    }

    gRtxLightLinkMasks.assign(static_cast<size_t>(objCount) * kRtxLightLinkWordsPerObj, 0u);
    std::memcpy(gRtxLightLinkMasks.data(), defaultSlot0, sizeof(defaultSlot0));

    bool anyCustom = false;
    for (uint32_t w = 0; w < kRtxLightLinkWordsPerObj; ++w) {
        if (defaultSlot0[w] != fullMask[w]) { anyCustom = true; break; }
    }

    MDagPathArray linked;
    for (uint32_t objId = 1u; objId < objCount; ++objId) {
        uint32_t* dst = gRtxLightLinkMasks.data() + static_cast<size_t>(objId) * kRtxLightLinkWordsPerObj;
        const MDagPath& mp = gRtxLightLinkObjPaths[objId];
        if (!mp.isValid()) {
            std::memcpy(dst, defaultSlot0, sizeof(defaultSlot0));
            continue;
        }
        linked.clear();
        if (ll.getLinkedLights(mp, MObject::kNullObj, linked)) {
            for (unsigned k = 0; k < linked.length(); ++k) {
                auto it = lightPathToIdx.find(linked[k].fullPathName().asChar());
                if (it != lightPathToIdx.end()) {
                    int li = it->second;
                    dst[static_cast<uint32_t>(li) >> 5u] |= (1u << (static_cast<uint32_t>(li) & 31u));
                }
            }
            for (uint32_t w = 0; w < kRtxLightLinkWordsPerObj; ++w) {
                dst[w] |= legacyMeshLightMask[w];
            }
            if (!anyCustom) {
                for (uint32_t w = 0; w < kRtxLightLinkWordsPerObj; ++w) {
                    if (dst[w] != fullMask[w]) { anyCustom = true; break; }
                }
            }
        } else {
            std::memcpy(dst, defaultSlot0, sizeof(defaultSlot0));
        }
    }

    if (!anyCustom) {
        if (gRtxLightLinkActiveObjCount != 0u) {
            gRtxAsync.waitIdle();
            gRtxLightLinkActiveObjCount = 0u;
            gRtxLightLinkHash = 0ull;
            gRtxEngine.resetAccumulation();
        }
        return;
    }

    uint64_t maskHash = 1469598103934665603ULL ^ objCount;
    for (uint32_t w : gRtxLightLinkMasks) {
        maskHash ^= static_cast<uint64_t>(w);
        maskHash *= 1099511628211ULL;
    }
    if (maskHash == 0ull) maskHash = 1ull;
    gRtxLightLinkActiveObjCount = objCount;
    if (maskHash != gRtxLightLinkHash) {
        gRtxAsync.waitIdle();
        gRtxEngine.uploadLightLinkMasks(gRtxLightLinkMasks.data(), objCount);
        gRtxLightLinkHash = maskHash;
        gRtxEngine.resetAccumulation();
    }
}

struct FrameProfileStats {
    std::chrono::steady_clock::time_point frameStart;
    std::chrono::steady_clock::time_point basePre;
    std::chrono::steady_clock::time_point toonPre;
    std::chrono::steady_clock::time_point transPre;
    std::chrono::steady_clock::time_point imgPre;
    std::chrono::steady_clock::time_point ovPre;
    double setupTotalMs = 0.0;
    double lightsMs = 0.0;
    double visHashMs = 0.0;
    double staticHashMs = 0.0;
    double dynCpuMs = 0.0;
    double rtxSyncMs = 0.0;
    double basePassMs = 0.0;
    double toonPassMs = 0.0;
    double multiPassMs = 0.0;
    double transPassMs = 0.0;
    double imgPlaneMs = 0.0;
    double rtxRenderMs = 0.0;
    double rtxGlMs = 0.0;
    double fullFgMs = 0.0;
    double selWireMs = 0.0;
    double ovPassMs = 0.0;
    double overrideTotalMs = 0.0;
};
static FrameProfileStats gFrameProf;
static std::string gFrameProfStr;

static std::mutex gRtxInitMutex;
static std::thread gRtxInitThread;
static std::atomic<bool> gRtxInitStarted{ false };
static std::atomic<bool> gRtxInitDone{ false };
static std::string gRtxInitAsyncError;

static void startRtxPreinitAsync(const std::string& shaderDir) {
    if (shaderDir.empty() || gRtxInitDone.load(std::memory_order_acquire)) return;
    std::lock_guard<std::mutex> lk(gRtxInitMutex);
    if (gRtxInitStarted.load(std::memory_order_relaxed) || gRtxInitTried) return;
    gRtxInitStarted.store(true, std::memory_order_release);
    gRtxInitThread = std::thread([shaderDir]() {
        bool ok = gRtxEngine.initialize(shaderDir);
        if (!ok) {
            gRtxInitAsyncError = gRtxEngine.lastError();
        }
        gRtxInitDone.store(true, std::memory_order_release);
    });
}

static void waitRtxPreinit() {
    std::lock_guard<std::mutex> lk(gRtxInitMutex);
    if (gRtxInitThread.joinable()) {
        gRtxInitThread.join();
    }
    if (gRtxInitStarted.load(std::memory_order_acquire)) {
        gRtxInitTried = true;
        if (!gRtxEngine.isAvailable() && !gRtxInitAsyncError.empty()) {
            gLastError = "RTX init failed: " + gRtxInitAsyncError;
        }
    }
}

// 16-direction cached SkyDome Visibility Atlas (4x4 tiles of 512x512 in 2048x2048 R32F)
static constexpr int kSkyVisTiles = 16;
static constexpr unsigned kSkyVisAtlasRes = 2048;
static constexpr unsigned kSkyVisTileRes = 512;
struct SkyVisAtlasTargets {
    MRenderTarget* color = nullptr;
    MRenderTarget* depth = nullptr;
    MRenderTarget* list[2] = {nullptr, nullptr};
    void release() {
        auto renderer = MRenderer::theRenderer();
        auto mgr = renderer ? renderer->getRenderTargetManager() : nullptr;
        if (color && mgr) mgr->releaseRenderTarget(color);
        if (depth && mgr) mgr->releaseRenderTarget(depth);
        color = depth = nullptr;
        list[0] = list[1] = nullptr;
    }
    bool ensure() {
        if (color && depth) return true;
        auto renderer = MRenderer::theRenderer();
        auto mgr = renderer ? renderer->getRenderTargetManager() : nullptr;
        if (!mgr) return false;
        MRenderTargetDescription cDesc("ReaPencilSkyVisColor", kSkyVisAtlasRes, kSkyVisAtlasRes, 1, kR32_FLOAT, 0, false);
        MRenderTargetDescription dDesc("ReaPencilSkyVisDepth", kSkyVisAtlasRes, kSkyVisAtlasRes, 1, kD24S8, 0, false);
        color = mgr->acquireRenderTarget(cDesc);
        depth = mgr->acquireRenderTarget(dDesc);
        if (!color || !depth) { release(); return false; }
        list[0] = color;
        list[1] = depth;
        return true;
    }
};
static SkyVisAtlasTargets gSkyVisTargets;
static MMatrix gSkyVisView[kSkyVisTiles];
static MMatrix gSkyVisProj[kSkyVisTiles];
static MMatrix gSkyVisVP[kSkyVisTiles];
static float gSkyVisDirBias[kSkyVisTiles * 4] = {};
static float gSkyVisRange[kSkyVisTiles * 4] = {};
static bool gSkyVisReadyThisFrame = false;
static bool gSkyVisValid = false;
static bool gSkyVisEverRendered = false;
static unsigned gSkyVisCachedGeomGen = ~0u;
static int gCurrentSkyVisTile = -1;

// Multi-light shadow map runtime state + caching (slots 0..3; slot 0 also used by aiToon)
static ShadowSlotState gShadowSlots[kMaxShadowSlots];
static int gCurrentShadowSlot = 0;
static MShaderInstance* gShadowShader = nullptr;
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

typedef void (*RetainedDirtyFn)(int);
static RetainedDirtyFn resolveRetainedSetDirty() {
    HMODULE mod = GetModuleHandleW(L"reaPencilDraw227.mll");
    if (!mod) return nullptr;
    return reinterpret_cast<RetainedDirtyFn>(GetProcAddress(mod, "rt_set_dirty"));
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
    gUdimSlots.clear();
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
    if (gQuadDrawClayShader && shaderMgr) {
        shaderMgr->releaseShader(gQuadDrawClayShader);
    }
    gQuadDrawClayShader = nullptr;
    if (gDefaultMatShader && shaderMgr) {
        shaderMgr->releaseShader(gDefaultMatShader);
    }
    gDefaultMatShader = nullptr;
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
    for (int s = 0; s < kMaxShadowSlots; ++s) {
        gShadowSlots[s].targets.release();
        gShadowSlots[s].valid = false;
        gShadowSlots[s].everRendered = false;
        gShadowSlots[s].readyThisFrame = false;
    }
    gSkyVisTargets.release();
    gSkyVisValid = false;
    gSkyVisEverRendered = false;
    gSkyVisReadyThisFrame = false;
}

static uint16_t floatToHalf(float f) {
    if (f > 65000.0f) f = 65000.0f;
    else if (f < -65000.0f) f = -65000.0f;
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
            if (generateMips) {
                if (slot.rtxRgba16f.size() >= totalFloats) {
                    desc.fFormat = kR16G16B16A16_FLOAT;
                    desc.fBytesPerRow = slot.width * 8;
                    desc.fBytesPerSlice = desc.fBytesPerRow * slot.height;
                    slot.texture = texMgr->acquireTexture(texName.c_str(), desc, slot.rtxRgba16f.data(), true);
                } else {
                    continue;
                }
            } else {
                if (slot.rgba.size() < totalFloats) continue;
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

static bool gSetupTimeChangedThisFrame = false;
static double gLastSetupTimelineVal = -1e30;
static uint64_t gSetupSceneGenThisFrame = 0ull;

static void updateDirectionalLights() {
    gLightCount = 0;
    MStatus status;
    const bool motionActive = isPlaybackActive() || gSetupTimeChangedThisFrame;
    bool needRescan = (gCachedDirLightRev != gBucketRevision) || (!motionActive && (gFrameCounter - gCachedDirLightFrame) >= 120u);
    if (!needRescan) {
        for (const auto& p : gCachedDirLightPaths) {
            if (!p.isValid()) { needRescan = true; break; }
        }
    }
    if (needRescan) {
        gCachedDirLightPaths.clear();
        MItDag it(MItDag::kDepthFirst, MFn::kDirectionalLight, &status);
        if (status) {
            for (; !it.isDone(); it.next()) {
                MDagPath p;
                if (it.getPath(p) && p.isValid()) gCachedDirLightPaths.push_back(p);
            }
        }
        gCachedDirLightRev = gBucketRevision;
        gCachedDirLightFrame = gFrameCounter;
    }

    for (size_t li = 0; li < gCachedDirLightPaths.size() && gLightCount < 4; ++li) {
        const MDagPath& path = gCachedDirLightPaths[li];
        if (!path.isValid() || !path.isVisible()) continue;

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
    // Prefer tight bounds around active Arnold-shaded meshes (avoids giant sky backdrops inflating shadow frustums)
    if (gHasPbrBuckets && !gActiveMeshMap.empty()) {
        for (const auto& kv : gActiveMeshMap) {
            const auto& path = kv.second.dagPath;
            if (!path.isValid() || !path.isVisible()) continue;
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
    }
    if (!any) {
        MItDag it(MItDag::kDepthFirst, MFn::kMesh, &status);
        if (!status) return false;
        for (; !it.isDone(); it.next()) {
            MDagPath path;
            if (!it.getPath(path) || !path.isValid() || !path.isVisible()) continue;
            MFnDagNode fn(path, &status);
            if (!status || fn.isIntermediateObject()) continue;
            MStatus csSt;
            MPlug csPlug = fn.findPlug("castsShadows", true, &csSt);
            if (csSt && !csPlug.asBool()) continue;
            MBoundingBox local = fn.boundingBox(&status);
            if (!status) continue;
            MMatrix wm = path.inclusiveMatrix(&status);
            if (!status) continue;
            local.transformUsing(wm);
            outBox.expand(local);
            any = true;
        }
    }
    if (any) {
        gCachedSceneBox = outBox;
        gCachedBoxGeomGen = gSceneGeomGeneration;
    }
    return any;
}

static void kelvinToLinearRgb(float kelvin, float& outR, float& outG, float& outB) {
    float t = std::clamp(kelvin, 1000.0f, 40000.0f) / 100.0f;
    float r, g, b;
    if (t <= 66.0f) {
        r = 1.0f;
        g = std::clamp(0.39008158f * std::log(std::max(t, 1.0f)) - 0.63184144f, 0.0f, 1.0f);
        if (t <= 19.0f) b = 0.0f;
        else b = std::clamp(0.54320679f * std::log(std::max(t - 10.0f, 1.0f)) - 1.19625409f, 0.0f, 1.0f);
    } else {
        r = std::clamp(1.29293619f * std::pow(t - 60.0f, -0.13320476f), 0.0f, 1.0f);
        g = std::clamp(1.12989086f * std::pow(t - 60.0f, -0.07551485f), 0.0f, 1.0f);
        b = 1.0f;
    }
    // Convert sRGB approximation to linear
    outR = std::pow(r, 2.2f);
    outG = std::pow(g, 2.2f);
    outB = std::pow(b, 2.2f);
}

static float readFloatPlug(const MFnDependencyNode& fn, const char* name, float defVal) {
    MStatus st;
    MPlug plug = fn.findPlug(name, true, &st);
    return st ? plug.asFloat() : defVal;
}

static bool readBoolPlug(const MFnDependencyNode& fn, const char* name, bool defVal) {
    MStatus st;
    MPlug plug = fn.findPlug(name, true, &st);
    return st ? plug.asBool() : defVal;
}

static void readColorPlug(const MFnDependencyNode& fn, const char* name, float& r, float& g, float& b) {
    r = g = b = 1.0f;
    MStatus st;
    MPlug plug = fn.findPlug(name, true, &st);
    if (!st || !plug.isCompound() || plug.numChildren() < 3) return;
    r = plug.child(0).asFloat();
    g = plug.child(1).asFloat();
    b = plug.child(2).asFloat();
}

static bool isLegacyMeshLightNode(const MObject& node) {
    if (!node.hasFn(MFn::kMesh)) return false;
    MStatus st;
    MFnDagNode fnDag(node, &st);
    if (!st || fnDag.isIntermediateObject()) return false;
    MFnDependencyNode fnDep(node, &st);
    if (!st) return false;
    MPlug trPlug = fnDep.findPlug("aiTranslator", true, &st);
    if (!st) return false;
    return trPlug.asString() == "mesh_light";
}

static bool isLegacyMeshLightPath(const MDagPath& path) {
    if (!path.isValid()) return false;
    if (isLegacyMeshLightNode(path.node())) return true;
    MDagPath sp = path;
    if (sp.extendToShape() == MS::kSuccess && sp.isValid()) {
        return isLegacyMeshLightNode(sp.node());
    }
    return false;
}

static uint32_t packHalf2Vp(float u, float v) {
    return static_cast<uint32_t>(floatToHalf(u)) | (static_cast<uint32_t>(floatToHalf(v)) << 16u);
}

static bool extractMeshLightTriangles(
    const MDagPath& meshPath,
    uint32_t lightIdx,
    std::vector<reatoon_rtx::RtxMeshLightTri>& outTris,
    uint32_t& outFirstTri,
    uint32_t& outTriCount,
    float& outTotalArea,
    float outCenter[3],
    float& outRadius
) {
    outFirstTri = static_cast<uint32_t>(outTris.size());
    outTriCount = 0u;
    outTotalArea = 0.0f;
    outCenter[0] = outCenter[1] = outCenter[2] = 0.0f;
    outRadius = 0.0f;
    constexpr size_t kMaxMeshLightTris = 262144u;
    if (!meshPath.isValid() || outTris.size() >= kMaxMeshLightTris) return false;

    MStatus st;
    MFnMesh fnMesh(meshPath, &st);
    if (!st) return false;
    const int numPolys = fnMesh.numPolygons(&st);
    const unsigned nPts = static_cast<unsigned>(fnMesh.numVertices(&st));
    const float* rawPts = fnMesh.getRawPoints(&st);
    if (!st || numPolys <= 0 || nPts == 0u || !rawPts) return false;

    MMatrix worldMat = meshPath.inclusiveMatrix(&st);
    if (!st) worldMat.setToIdentity();
    const bool flipWinding = (worldMat.det4x4() < 0.0);

    const double* wm = &worldMat.matrix[0][0];
    const float m00 = static_cast<float>(wm[0]), m01 = static_cast<float>(wm[1]), m02 = static_cast<float>(wm[2]);
    const float m10 = static_cast<float>(wm[4]), m11 = static_cast<float>(wm[5]), m12 = static_cast<float>(wm[6]);
    const float m20 = static_cast<float>(wm[8]), m21 = static_cast<float>(wm[9]), m22 = static_cast<float>(wm[10]);
    const float tx  = static_cast<float>(wm[12]), ty = static_cast<float>(wm[13]), tz = static_cast<float>(wm[14]);

    std::vector<float> wPts(static_cast<size_t>(nPts) * 3u);
    for (unsigned i = 0; i < nPts; ++i) {
        float x = rawPts[i * 3 + 0], y = rawPts[i * 3 + 1], z = rawPts[i * 3 + 2];
        wPts[i * 3 + 0] = x * m00 + y * m10 + z * m20 + tx;
        wPts[i * 3 + 1] = x * m01 + y * m11 + z * m21 + ty;
        wPts[i * 3 + 2] = x * m02 + y * m12 + z * m22 + tz;
    }

    MIntArray polyCounts, polyVerts;
    if (!fnMesh.getVertices(polyCounts, polyVerts)) return false;

    MFloatArray uArr, vArr;
    MIntArray uvCounts, uvIds;
    bool hasUvs = static_cast<bool>(fnMesh.getUVs(uArr, vArr)) &&
                  static_cast<bool>(fnMesh.getAssignedUVs(uvCounts, uvIds)) &&
                  uArr.length() > 0 && uvIds.length() > 0 &&
                  uvCounts.length() == static_cast<unsigned>(numPolys);

    bool hasNgon = false;
    for (unsigned f = 0; f < polyCounts.length(); ++f) {
        if (polyCounts[f] > 4) { hasNgon = true; break; }
    }
    MIntArray triCounts, triVerts;
    if (hasNgon) {
        if (!fnMesh.getTriangles(triCounts, triVerts) || triVerts.length() < 3) return false;
    }

    float bMin[3] = { 1e30f, 1e30f, 1e30f };
    float bMax[3] = { -1e30f, -1e30f, -1e30f };
    double totalAreaD = 0.0;

    auto emitTri = [&](int v0, int v1, int v2, uint32_t hUv0, uint32_t hUv1, uint32_t hUv2) {
        if (outTris.size() >= kMaxMeshLightTris) return;
        if (v0 < 0 || v1 < 0 || v2 < 0 ||
            static_cast<unsigned>(v0) >= nPts || static_cast<unsigned>(v1) >= nPts || static_cast<unsigned>(v2) >= nPts) return;
        if (flipWinding) {
            std::swap(v1, v2);
            std::swap(hUv1, hUv2);
        }
        const float* p0 = &wPts[static_cast<size_t>(v0) * 3u];
        const float* p1 = &wPts[static_cast<size_t>(v1) * 3u];
        const float* p2 = &wPts[static_cast<size_t>(v2) * 3u];
        float e1x = p1[0] - p0[0], e1y = p1[1] - p0[1], e1z = p1[2] - p0[2];
        float e2x = p2[0] - p0[0], e2y = p2[1] - p0[1], e2z = p2[2] - p0[2];
        float cx = e1y * e2z - e1z * e2y;
        float cy = e1z * e2x - e1x * e2z;
        float cz = e1x * e2y - e1y * e2x;
        float area = 0.5f * std::sqrt(cx * cx + cy * cy + cz * cz);
        if (area <= 1e-10f) return;

        for (int c = 0; c < 3; ++c) {
            bMin[c] = std::min(bMin[c], std::min(p0[c], std::min(p1[c], p2[c])));
            bMax[c] = std::max(bMax[c], std::max(p0[c], std::max(p1[c], p2[c])));
        }
        totalAreaD += static_cast<double>(area);

        reatoon_rtx::RtxMeshLightTri t = {};
        t.p0[0] = p0[0]; t.p0[1] = p0[1]; t.p0[2] = p0[2];
        t.p1[0] = p1[0]; t.p1[1] = p1[1]; t.p1[2] = p1[2];
        t.p2[0] = p2[0]; t.p2[1] = p2[1]; t.p2[2] = p2[2];
        t.area = area;
        t.cdf = static_cast<float>(totalAreaD);
        t.lightIdx = lightIdx;
        t.uv0 = hUv0;
        t.uv1 = hUv1;
        t.uv2 = hUv2;
        outTris.push_back(t);
    };

    const uint32_t kZeroUv = packHalf2Vp(0.0f, 0.0f);
    unsigned vOff = 0u, uvOff = 0u, tvOff = 0u;
    for (int f = 0; f < numPolys; ++f) {
        const unsigned pc = static_cast<unsigned>(polyCounts[f]);
        const unsigned uvc = hasUvs ? static_cast<unsigned>(uvCounts[f]) : 0u;
        auto cornerUv = [&](unsigned ci) -> uint32_t {
            if (!hasUvs || uvc != pc || ci >= uvc) return kZeroUv;
            int uid = uvIds[uvOff + ci];
            if (uid < 0 || static_cast<unsigned>(uid) >= uArr.length()) return kZeroUv;
            return packHalf2Vp(uArr[uid], vArr[uid]);
        };
        if (!hasNgon) {
            if (pc == 3u) {
                emitTri(polyVerts[vOff], polyVerts[vOff + 1], polyVerts[vOff + 2],
                        cornerUv(0), cornerUv(1), cornerUv(2));
            } else if (pc == 4u) {
                emitTri(polyVerts[vOff], polyVerts[vOff + 1], polyVerts[vOff + 2],
                        cornerUv(0), cornerUv(1), cornerUv(2));
                emitTri(polyVerts[vOff], polyVerts[vOff + 2], polyVerts[vOff + 3],
                        cornerUv(0), cornerUv(2), cornerUv(3));
            }
        } else {
            const unsigned tc = static_cast<unsigned>(triCounts[f]);
            auto findUvForVert = [&](int vid) -> uint32_t {
                if (!hasUvs || uvc != pc) return kZeroUv;
                for (unsigned ci = 0; ci < pc; ++ci) {
                    if (polyVerts[vOff + ci] == vid) return cornerUv(ci);
                }
                return kZeroUv;
            };
            for (unsigned ti = 0; ti < tc; ++ti) {
                int a = triVerts[tvOff + ti * 3 + 0];
                int b = triVerts[tvOff + ti * 3 + 1];
                int c = triVerts[tvOff + ti * 3 + 2];
                emitTri(a, b, c, findUvForVert(a), findUvForVert(b), findUvForVert(c));
            }
            tvOff += tc * 3u;
        }
        vOff += pc;
        uvOff += uvc;
    }

    outTriCount = static_cast<uint32_t>(outTris.size()) - outFirstTri;
    if (outTriCount == 0u || totalAreaD <= 1e-10) {
        outTris.resize(outFirstTri);
        outTriCount = 0u;
        return false;
    }
    const double invTotal = 1.0 / totalAreaD;
    for (uint32_t i = 0; i < outTriCount; ++i) {
        outTris[outFirstTri + i].cdf = static_cast<float>(static_cast<double>(outTris[outFirstTri + i].cdf) * invTotal);
    }
    outTris[outFirstTri + outTriCount - 1u].cdf = 1.0f;
    outTotalArea = static_cast<float>(totalAreaD);
    outCenter[0] = 0.5f * (bMin[0] + bMax[0]);
    outCenter[1] = 0.5f * (bMin[1] + bMax[1]);
    outCenter[2] = 0.5f * (bMin[2] + bMax[2]);
    float dx = bMax[0] - outCenter[0], dy = bMax[1] - outCenter[1], dz = bMax[2] - outCenter[2];
    outRadius = std::max(std::sqrt(dx * dx + dy * dy + dz * dz), 1e-3f);
    return true;
}

static void updatePbrLightsAndSky() {
    gPbrLightCount = 0;
    gRtxLightBlockers.clear();
    gRtxMeshLightTris.clear();
    std::unordered_map<std::string, uint32_t> blockerNameToIdx;
    gSkyDomeActive = false;
    gSkyVolumeScale = 0.0f;

    MStatus status;
    const bool playingLights = isPlaybackActive() || gSetupTimeChangedThisFrame;
    bool needRescan = (gCachedPbrLightRev != gBucketRevision) || (!playingLights && (gFrameCounter - gCachedPbrLightFrame) >= 120u);
    if (!needRescan) {
        for (const auto& p : gCachedPbrLightPaths) {
            if (!p.isValid()) { needRescan = true; break; }
        }
    }
    if (needRescan) {
        gCachedPbrLightPaths.clear();
        MItDag it(MItDag::kDepthFirst, MFn::kDagNode, &status);
        if (status) {
            for (; !it.isDone(); it.next()) {
                MObject node = it.currentItem();
                bool isMayaLight = node.hasFn(MFn::kDirectionalLight) || node.hasFn(MFn::kPointLight)
                                || node.hasFn(MFn::kSpotLight) || node.hasFn(MFn::kAreaLight);
                bool isAiLight = false;
                if (!isMayaLight) {
                    if (node.hasFn(MFn::kMesh)) {
                        isAiLight = isLegacyMeshLightNode(node);
                    } else if (node.hasFn(MFn::kTransform) || node.hasFn(MFn::kJoint) || node.hasFn(MFn::kCamera)) {
                        continue;
                    } else {
                        MFnDependencyNode fnDep(node, &status);
                        if (status) {
                            MString tn = fnDep.typeName();
                            isAiLight = (tn == "aiSkyDomeLight" || tn == "aiAreaLight" || tn == "aiMeshLight");
                        }
                    }
                }
                if (isMayaLight || isAiLight) {
                    MDagPath p;
                    if (it.getPath(p) && p.isValid()) gCachedPbrLightPaths.push_back(p);
                }
            }
        }
        gCachedPbrLightRev = gBucketRevision;
        gCachedPbrLightFrame = gFrameCounter;
    }

    int nextShadowSlot = 0;
    // Reserve slot 0 if directional light 0 exists and aiToon needs it; otherwise slot 0..3 go to PBR shadow lights
    bool hasDir0 = (gLightCount > 0 && gLights[0].castShadows && gLights[0].shadowDensity > 0.0f);

    for (const MDagPath& path : gCachedPbrLightPaths) {
        if (!path.isValid()) continue;
        MObject node = path.node();
        MFnDependencyNode fnDep(node, &status);
        if (!status) continue;
        MString tname = fnDep.typeName();

        bool isSky = (tname == "aiSkyDomeLight");
        bool isAiArea = (tname == "aiAreaLight");
        bool isAiMeshLight = (tname == "aiMeshLight");
        bool isLegacyMeshLight = (!isAiMeshLight && isLegacyMeshLightNode(node));
        bool isMeshLight = (isAiMeshLight || isLegacyMeshLight);
        bool isMayaDir = node.hasFn(MFn::kDirectionalLight);
        bool isMayaPt = node.hasFn(MFn::kPointLight);
        bool isMayaSpot = node.hasFn(MFn::kSpotLight);
        bool isMayaArea = node.hasFn(MFn::kAreaLight);
        if (!isSky && !isAiArea && !isMeshLight && !isMayaDir && !isMayaPt && !isMayaSpot && !isMayaArea) continue;
        if (!path.isVisible()) continue;

        if (isSky) {
            float intensity = readFloatPlug(fnDep, "intensity", 1.0f);
            float expVal = readFloatPlug(fnDep, "exposure", readFloatPlug(fnDep, "aiExposure", 0.0f));
            float effInt = intensity * std::pow(2.0f, expVal);
            float aiDiff = readFloatPlug(fnDep, "aiDiffuse", 1.0f);
            float aiSpec = readFloatPlug(fnDep, "aiSpecular", 1.0f);
            float cr = 1.0f, cg = 1.0f, cb = 1.0f;
            MStatus cSt;
            MPlug cPlug = fnDep.findPlug("color", true, &cSt);
            bool colorConnected = (cSt && cPlug.isDestination());
            if (!colorConnected) {
                readColorPlug(fnDep, "color", cr, cg, cb);
            }
            if (readBoolPlug(fnDep, "aiUseColorTemperature", false)) {
                float kr, kg, kb;
                kelvinToLinearRgb(readFloatPlug(fnDep, "aiColorTemperature", 6500.0f), kr, kg, kb);
                cr *= kr; cg *= kg; cb *= kb;
            }
            MMatrix world = path.inclusiveMatrix(&status);
            MMatrix invRot;
            invRot.setToIdentity();
            if (status) {
                MVector rx(world(0, 0), world(0, 1), world(0, 2));
                MVector ry(world(1, 0), world(1, 1), world(1, 2));
                MVector rz(world(2, 0), world(2, 1), world(2, 2));
                if (rx.length() > 1e-8) rx.normalize(); else rx = MVector(1, 0, 0);
                if (ry.length() > 1e-8) ry.normalize(); else ry = MVector(0, 1, 0);
                if (rz.length() > 1e-8) rz.normalize(); else rz = MVector(0, 0, 1);
                // World-to-local rotation (row-vector convention: localDir = worldDir * invRot)
                double m[4][4] = {
                    { rx.x, ry.x, rz.x, 0.0 },
                    { rx.y, ry.y, rz.y, 0.0 },
                    { rx.z, ry.z, rz.z, 0.0 },
                    { 0.0,  0.0,  0.0,  1.0 }
                };
                invRot = MMatrix(m);
            }
            gSkyInvRot = invRot;
            gSkyParams[0] = aiDiff;
            gSkyParams[1] = aiSpec;
            gSkyParams[2] = std::max(0.0f, effInt);
            gSkyParams[3] = gSkyBandCount;
            gSkyColorTint[0] = cr;
            gSkyColorTint[1] = cg;
            gSkyColorTint[2] = cb;
            gSkyColorTint[3] = 1.0f;
            gSkyCastShadows = readBoolPlug(fnDep, "aiCastShadows", true);
            gSkyCameraVis = (readFloatPlug(fnDep, "camera", 1.0f) > 0.01f) ? 1u : 0u;
            gSkyVolumeScale = std::max(0.0f, readFloatPlug(fnDep, "aiVolume", 0.0f));
            gSkyDomeActive = (effInt > 0.0f) && (gSkyIblUploaded || !colorConnected);
            continue;
        }

        if (gPbrLightCount >= kMaxPbrLights) continue;

        float intensity = readFloatPlug(fnDep, "intensity", 1.0f);
        float expVal = (isAiArea || isMeshLight)
            ? readFloatPlug(fnDep, "exposure", readFloatPlug(fnDep, "aiExposure", 0.0f))
            : readFloatPlug(fnDep, "aiExposure", 0.0f);
        float effInt = intensity * std::pow(2.0f, expVal);
        if (effInt <= 0.0f) continue;

        float cr = 1.0f, cg = 1.0f, cb = 1.0f;
        readColorPlug(fnDep, "color", cr, cg, cb);
        if (readBoolPlug(fnDep, "aiUseColorTemperature", false)) {
            float kr, kg, kb;
            kelvinToLinearRgb(readFloatPlug(fnDep, "aiColorTemperature", 6500.0f), kr, kg, kb);
            cr *= kr; cg *= kg; cb *= kb;
        }

        bool emitDiff = readBoolPlug(fnDep, "emitDiffuse", readBoolPlug(fnDep, "lightDiffuse", true));
        bool emitSpec = readBoolPlug(fnDep, "emitSpecular", readBoolPlug(fnDep, "lightSpecular", true));
        float aiDiff = readFloatPlug(fnDep, "aiDiffuse", 1.0f);
        float aiSpec = readFloatPlug(fnDep, "aiSpecular", 1.0f);
        float aiVol = std::max(0.0f, readFloatPlug(fnDep, "aiVolume", 1.0f));
        float aiInd = std::max(0.0f, readFloatPlug(fnDep, "aiIndirect", 1.0f));
        if ((!emitDiff || aiDiff <= 0.0f) && (!emitSpec || aiSpec <= 0.0f) && (aiVol <= 0.0f)) continue;

        bool castShd = readBoolPlug(fnDep, "aiCastShadows", true);
        bool castVolShd = readBoolPlug(fnDep, "aiCastVolumetricShadows", true) && castShd;
        float shdDens = readFloatPlug(fnDep, "aiShadowDensity", 1.0f);
        bool isNorm = readBoolPlug(fnDep, "aiNormalize", true);

        MMatrix world = path.inclusiveMatrix(&status);
        if (!status) continue;
        MPoint wPos = MPoint(0.0, 0.0, 0.0) * world;

        auto& slot = gPbrLights[gPbrLightCount];
        slot = PbrLightSlot{};
        slot.dagPath = path;
        slot.castShadows = castShd && (shdDens > 0.0f);
        slot.shadowDensity = shdDens;
        slot.volumeScale = aiVol;
        slot.indirectScale = aiInd;
        slot.castVolShadows = castVolShd && (shdDens > 0.0f);
        slot.colorInt[0] = cr * effInt;
        slot.colorInt[1] = cg * effInt;
        slot.colorInt[2] = cb * effInt;
        slot.colorInt[3] = shdDens;

        int flags = (emitDiff ? 1 : 0) | (emitSpec ? 2 : 0) | (isNorm ? 4 : 0);

        if (isMayaDir) {
            MVector toLight = MVector(0.0, 0.0, 1.0) * world;
            if (toLight.length() > 1e-8) toLight.normalize();
            else toLight = MVector(0.0, 1.0, 0.0);
            slot.type = 0;
            slot.posType[3] = 0.0f;
            slot.dirFlags[0] = static_cast<float>(toLight.x);
            slot.dirFlags[1] = static_cast<float>(toLight.y);
            slot.dirFlags[2] = static_cast<float>(toLight.z);
            slot.axisU[3] = aiDiff;
            slot.axisV[3] = aiSpec;
        } else if (isMayaPt) {
            slot.type = 1;
            slot.posType[0] = static_cast<float>(wPos.x);
            slot.posType[1] = static_cast<float>(wPos.y);
            slot.posType[2] = static_cast<float>(wPos.z);
            slot.posType[3] = 1.0f;
            slot.extra[3] = readFloatPlug(fnDep, "aiRadius", 0.0f);
            slot.axisU[3] = aiDiff;
            slot.axisV[3] = aiSpec;
            // Keep slot.castShadows intact for DXR 360-deg raytraced shadows!
            // (VP2 2D shadow-map slot assignment skips slot.type == 1 below.)
        } else if (isMayaSpot) {
            MVector vx = MVector(1.0, 0.0, 0.0) * world;
            MVector vy = MVector(0.0, 1.0, 0.0) * world;
            MVector emitDir = MVector(0.0, 0.0, -1.0) * world;
            if (vx.length() > 1e-8) vx.normalize(); else vx = MVector(1.0, 0.0, 0.0);
            if (vy.length() > 1e-8) vy.normalize(); else vy = MVector(0.0, 1.0, 0.0);
            if (emitDir.length() > 1e-8) emitDir.normalize();
            else emitDir = MVector(0.0, -1.0, 0.0);
            MFnSpotLight fnSpot(path, &status);
            double coneRad = status ? fnSpot.coneAngle() : 0.785398;
            double penRad = status ? fnSpot.penumbraAngle() : 0.0;
            double dropoff = status ? fnSpot.dropOff() : 0.0;
            double halfCone = 0.5 * coneRad;
            double innerHalf = (penRad >= 0.0) ? halfCone : std::max(0.0, halfCone + penRad);
            double outerHalf = (penRad >= 0.0) ? std::min(1.56, halfCone + penRad) : halfCone;

            slot.type = 2;
            slot.posType[0] = static_cast<float>(wPos.x);
            slot.posType[1] = static_cast<float>(wPos.y);
            slot.posType[2] = static_cast<float>(wPos.z);
            slot.posType[3] = 2.0f;
            slot.dirFlags[0] = static_cast<float>(emitDir.x);
            slot.dirFlags[1] = static_cast<float>(emitDir.y);
            slot.dirFlags[2] = static_cast<float>(emitDir.z);
            slot.extra[0] = static_cast<float>(std::cos(outerHalf));
            slot.extra[1] = static_cast<float>(std::cos(innerHalf));
            slot.extra[2] = static_cast<float>(dropoff);
            slot.extra[3] = readFloatPlug(fnDep, "aiRadius", 0.0f);
            slot.coneOuterRad = static_cast<float>(outerHalf);
            slot.axisU[0] = static_cast<float>(vx.x);
            slot.axisU[1] = static_cast<float>(vx.y);
            slot.axisU[2] = static_cast<float>(vx.z);
            slot.axisU[3] = aiDiff;
            slot.axisV[0] = static_cast<float>(vy.x);
            slot.axisV[1] = static_cast<float>(vy.y);
            slot.axisV[2] = static_cast<float>(vy.z);
            slot.axisV[3] = aiSpec;
            if (!gLightGoboMap.empty()) {
                auto itG = gLightGoboMap.find(path.fullPathName().asChar());
                if (itG != gLightGoboMap.end()) {
                    slot.goboTexId = itG->second.first;
                    slot.goboDensity = itG->second.second;
                }
            }
        } else if (isMeshLight) {
            // Arnold aiMeshLight or legacy mesh.aiTranslator == "mesh_light"
            MDagPath srcMeshPath;
            bool hasMesh = false;
            if (isLegacyMeshLight) {
                srcMeshPath = path;
                hasMesh = true;
            } else {
                MStatus imSt;
                MPlug inMeshPlug = fnDep.findPlug("inMesh", true, &imSt);
                if (imSt) {
                    MPlugArray imConns;
                    if (inMeshPlug.connectedTo(imConns, true, false) && imConns.length() > 0) {
                        MObject srcNode = imConns[0].node();
                        if (srcNode.hasFn(MFn::kMesh) && MDagPath::getAPathTo(srcNode, srcMeshPath) == MS::kSuccess && srcMeshPath.isValid()) {
                            hasMesh = true;
                        }
                    }
                }
            }
            if (!hasMesh) continue;

            uint32_t firstTri = 0u, triCount = 0u;
            float totalArea = 0.0f, bRadius = 0.0f;
            float bCenter[3] = { 0.0f, 0.0f, 0.0f };
            if (!extractMeshLightTriangles(srcMeshPath, static_cast<uint32_t>(gPbrLightCount), gRtxMeshLightTris, firstTri, triCount, totalArea, bCenter, bRadius)) {
                continue;
            }

            bool lightVis = readBoolPlug(fnDep, "lightVisible", false);
            bool showOrig = isAiMeshLight ? readBoolPlug(fnDep, "showOriginalMesh", false) : false;

            slot.type = 4;
            slot.posType[0] = bCenter[0];
            slot.posType[1] = bCenter[1];
            slot.posType[2] = bCenter[2];
            slot.posType[3] = 4.0f;
            slot.dirFlags[0] = 0.0f;
            slot.dirFlags[1] = 1.0f;
            slot.dirFlags[2] = 0.0f;
            slot.extra[0] = static_cast<float>(firstTri);
            slot.extra[1] = static_cast<float>(triCount);
            slot.extra[2] = 0.0f;
            slot.extra[3] = totalArea;
            slot.meshLightRadius = bRadius;
            slot.meshLightVisible = lightVis;
            slot.meshLightShowOrig = showOrig;
            slot.meshLightHasTlasSurface = (lightVis || !showOrig);
            slot.meshLightMeshPath = srcMeshPath;
            slot.axisU[3] = aiDiff;
            slot.axisV[3] = aiSpec;
            if (!gLightGoboMap.empty()) {
                auto itG = gLightGoboMap.find(path.fullPathName().asChar());
                if (itG != gLightGoboMap.end() && itG->second.first >= 0) {
                    slot.goboTexId = itG->second.first;
                    slot.goboDensity = itG->second.second;
                    float ktR = 1.0f, ktG = 1.0f, ktB = 1.0f;
                    if (readBoolPlug(fnDep, "aiUseColorTemperature", false)) {
                        kelvinToLinearRgb(readFloatPlug(fnDep, "aiColorTemperature", 6500.0f), ktR, ktG, ktB);
                    }
                    slot.colorInt[0] = ktR * effInt;
                    slot.colorInt[1] = ktG * effInt;
                    slot.colorInt[2] = ktB * effInt;
                }
            }
        } else {
            // Maya areaLight or Arnold aiAreaLight (quad spanning [-1, 1] x [-1, 1] in local XY, emitting along -Z)
            MVector vx = MVector(1.0, 0.0, 0.0) * world;
            MVector vy = MVector(0.0, 1.0, 0.0) * world;
            MVector emitDir = MVector(0.0, 0.0, -1.0) * world;
            double halfW = std::max(vx.length(), 1e-4);
            double halfH = std::max(vy.length(), 1e-4);
            vx /= halfW;
            vy /= halfH;
            if (emitDir.length() > 1e-8) emitDir.normalize();
            else emitDir = MVector(0.0, -1.0, 0.0);

            float spread = readFloatPlug(fnDep, "aiSpread", 1.0f);
            float area = static_cast<float>(4.0 * halfW * halfH);
            slot.quadRoundness = std::clamp(readFloatPlug(fnDep, "aiRoundness", 0.0f), 0.0f, 1.0f);
            slot.quadSoftEdge = std::clamp(readFloatPlug(fnDep, "aiSoftEdge", 0.0f), 0.0f, 1.0f);

            slot.type = 3;
            slot.posType[0] = static_cast<float>(wPos.x);
            slot.posType[1] = static_cast<float>(wPos.y);
            slot.posType[2] = static_cast<float>(wPos.z);
            slot.posType[3] = 3.0f;
            slot.dirFlags[0] = static_cast<float>(emitDir.x);
            slot.dirFlags[1] = static_cast<float>(emitDir.y);
            slot.dirFlags[2] = static_cast<float>(emitDir.z);
            slot.extra[0] = static_cast<float>(halfW);
            slot.extra[1] = static_cast<float>(halfH);
            slot.extra[2] = spread;
            slot.extra[3] = area;
            slot.axisU[0] = static_cast<float>(vx.x);
            slot.axisU[1] = static_cast<float>(vx.y);
            slot.axisU[2] = static_cast<float>(vx.z);
            slot.axisU[3] = aiDiff;
            slot.axisV[0] = static_cast<float>(vy.x);
            slot.axisV[1] = static_cast<float>(vy.y);
            slot.axisV[2] = static_cast<float>(vy.z);
            slot.axisV[3] = aiSpec;
            slot.coneOuterRad = 1.15f; // ~132 deg full frustum for area shadow
            if (!gLightGoboMap.empty()) {
                auto itG = gLightGoboMap.find(path.fullPathName().asChar());
                if (itG != gLightGoboMap.end() && itG->second.first >= 0) {
                    slot.goboTexId = itG->second.first;
                    slot.goboDensity = itG->second.second;
                    // Textured quad light color replaces the stale static RGB plug (keep color temp & exposure/intensity)
                    float ktR = 1.0f, ktG = 1.0f, ktB = 1.0f;
                    if (readBoolPlug(fnDep, "aiUseColorTemperature", false)) {
                        kelvinToLinearRgb(readFloatPlug(fnDep, "aiColorTemperature", 6500.0f), ktR, ktG, ktB);
                    }
                    slot.colorInt[0] = ktR * effInt;
                    slot.colorInt[1] = ktG * effInt;
                    slot.colorInt[2] = ktB * effInt;
                }
            }
        }

        // Parse optional Arnold aiLightDecay and aiLightBlocker filters attached to light.aiFilters[*]
        {
            MStatus fSt;
            MPlug filtPlug = fnDep.findPlug("aiFilters", true, &fSt);
            if (fSt && filtPlug.isArray()) {
                unsigned nEl = filtPlug.numElements();
                for (unsigned ei = 0; ei < nEl; ++ei) {
                    MPlug el = filtPlug.elementByPhysicalIndex(ei, &fSt);
                    if (!fSt) continue;
                    MPlugArray fConns;
                    if (!el.connectedTo(fConns, true, false) || fConns.length() == 0) continue;
                    MObject fNode = fConns[0].node();
                    MFnDependencyNode fnF(fNode, &fSt);
                    if (!fSt) continue;
                    MString fType = fnF.typeName();
                    if (fType == "aiLightDecay") {
                        if (readBoolPlug(fnF, "useNearAtten", false)) {
                            slot.decay[0] = std::max(readFloatPlug(fnF, "nearStart", 0.0f), 0.0f);
                            slot.decay[1] = std::max(readFloatPlug(fnF, "nearEnd", 0.0f), 0.0f);
                        }
                        if (readBoolPlug(fnF, "useFarAtten", false)) {
                            slot.decay[2] = std::max(readFloatPlug(fnF, "farStart", 0.0f), 0.0f);
                            slot.decay[3] = std::max(readFloatPlug(fnF, "farEnd", 0.0f), 0.0f);
                        }
                    } else if (fType == "aiLightBlocker") {
                        MDagPath bPath;
                        if (MDagPath::getAPathTo(fNode, bPath) == MS::kSuccess && bPath.isValid()) {
                            std::string bKey = bPath.fullPathName().asChar();
                            uint32_t bIdx = 0u;
                            auto itB = blockerNameToIdx.find(bKey);
                            if (itB != blockerNameToIdx.end()) {
                                bIdx = itB->second;
                            } else if (gRtxLightBlockers.size() < 64u) {
                                MStatus bSt;
                                MMatrix bWorld = bPath.inclusiveMatrix(&bSt);
                                if (!bSt) continue;
                                MMatrix bInv = bWorld.inverse();
                                reatoon_rtx::RtxLightBlocker blk = {};
                                for (int r = 0; r < 4; ++r) {
                                    for (int c = 0; c < 4; ++c) {
                                        blk.worldToLocal[r * 4 + c] = static_cast<float>(bInv(r, c));
                                    }
                                }
                                MStatus gSt;
                                MPlug gPlug = fnF.findPlug("geometryType", true, &gSt);
                                blk.geomType = gSt ? static_cast<uint32_t>(std::max(0, gPlug.asInt())) : 0u;
                                blk.density = readFloatPlug(fnF, "density", 1.0f);
                                blk.ramp = std::clamp(readFloatPlug(fnF, "ramp", 0.0f), -1.0f, 1.0f);
                                blk.roundness = std::clamp(readFloatPlug(fnF, "roundness", 0.0f), 0.0f, 1.0f);
                                blk.widthEdge = std::clamp(readFloatPlug(fnF, "widthEdge", 0.0f), 0.0f, 1.0f);
                                blk.heightEdge = std::clamp(readFloatPlug(fnF, "heightEdge", 0.0f), 0.0f, 1.0f);
                                MPlug axPlug = fnF.findPlug("rampAxis", true, &gSt);
                                blk.rampAxis = gSt ? static_cast<uint32_t>(std::clamp(axPlug.asInt(), 0, 2)) : 0u;
                                bIdx = static_cast<uint32_t>(gRtxLightBlockers.size());
                                gRtxLightBlockers.push_back(blk);
                                blockerNameToIdx.emplace(std::move(bKey), bIdx);
                            } else {
                                continue;
                            }
                            if (bIdx < 32u) slot.blockerMaskLo |= (1u << bIdx);
                            else if (bIdx < 64u) slot.blockerMaskHi |= (1u << (bIdx - 32u));
                        }
                    }
                }
            }
        }

        // Assign VP2 2D shadow map slot (0..3) — skip omnidirectional pointLights & meshLights (handled natively in DXR)
        int assignedSlot = -1;
        if (gShadowsEnabled && slot.castShadows && slot.type != 1 && slot.type != 4) {
            if (hasDir0 && slot.type == 0 && nextShadowSlot == 0) {
                assignedSlot = 0;
                nextShadowSlot = 1;
            } else {
                if (hasDir0 && nextShadowSlot == 0) nextShadowSlot = 1;
                if (nextShadowSlot < kMaxShadowSlots) {
                    assignedSlot = nextShadowSlot++;
                }
            }
        }
        slot.shadowSlot = assignedSlot;
        int packed = (flags & 15) | ((assignedSlot + 1) << 4);
        slot.dirFlags[3] = static_cast<float>(packed);
        ++gPbrLightCount;
    }
}

static bool prepareOrthoShadowSlot(
    int slotIdx, const float dir[3], float shadowDensity, unsigned res,
    bool& needsShadowPass, bool inInteraction
) {
    needsShadowPass = false;
    if (slotIdx < 0 || slotIdx >= kMaxShadowSlots || !gShadowsEnabled || shadowDensity <= 0.0f) return false;
    auto& st = gShadowSlots[slotIdx];

    float dd = std::abs(dir[0] - st.cachedDir[0]) + std::abs(dir[1] - st.cachedDir[1]) + std::abs(dir[2] - st.cachedDir[2]);
    bool changed = (st.cachedType != 0) || (dd > 1e-5f) || (st.cachedRes != res) || (st.cachedGeomGen != gSceneGeomGeneration);

    if (st.valid && st.targets.color && !changed) {
        st.params[3] = shadowDensity;
        return true;
    }
    if (inInteraction && st.everRendered && st.targets.color && st.cachedType == 0 && dd <= 1e-5f && st.cachedRes == res) {
        st.params[3] = shadowDensity;
        return true;
    }

    MBoundingBox box;
    if (!computeSceneShadowBounds(box)) return false;

    MPoint mn = box.min();
    MPoint mx = box.max();
    MPoint center = box.center();

    MVector Z(dir[0], dir[1], dir[2]);
    if (Z.length() < 1e-6) Z = MVector(0.0, 1.0, 0.0);
    Z.normalize();

    MVector upRef = (std::abs(Z.y) < 0.99) ? MVector(0.0, 1.0, 0.0) : MVector(1.0, 0.0, 0.0);
    MVector X = upRef ^ Z;
    X.normalize();
    MVector Y = Z ^ X;
    Y.normalize();

    double minX = 1e30, maxX = -1e30, minY = 1e30, maxY = -1e30, minZ = 1e30, maxZ = -1e30;
    for (int i = 0; i < 8; ++i) {
        MPoint corner((i & 1) ? mx.x : mn.x, (i & 2) ? mx.y : mn.y, (i & 4) ? mx.z : mn.z);
        MVector rel = corner - center;
        double lx = rel * X, ly = rel * Y, lz = rel * Z;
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
    st.view = MMatrix(v);

    double l = -halfXY, r = halfXY, b = -halfXY, t = halfXY;
    double p[4][4] = {
        { 2.0 / (r - l), 0.0, 0.0, 0.0 },
        { 0.0, 2.0 / (t - b), 0.0, 0.0 },
        { 0.0, 0.0, -2.0 / (farP - nearP), 0.0 },
        { -(r + l) / (r - l), -(t + b) / (t - b), -(farP + nearP) / (farP - nearP), 1.0 }
    };
    st.proj = MMatrix(p);
    st.viewProj = st.view * st.proj;
    st.isPersp = false;
    st.invFar = 1.0f;

    float orthoWidth = static_cast<float>(2.0 * halfXY);
    st.params[0] = orthoWidth / static_cast<float>(res);
    st.params[1] = static_cast<float>(farP - nearP);
    st.params[2] = 1.0f / static_cast<float>(res);
    st.params[3] = shadowDensity;

    if (!st.targets.ensure(res, slotIdx)) return false;

    st.cachedType = 0;
    st.cachedDir[0] = dir[0]; st.cachedDir[1] = dir[1]; st.cachedDir[2] = dir[2];
    st.cachedRes = res;
    st.cachedGeomGen = gSceneGeomGeneration;
    st.valid = true;
    st.everRendered = true;
    needsShadowPass = true;
    return true;
}

static bool preparePerspShadowSlot(
    int slotIdx, const PbrLightSlot& lt, unsigned res,
    bool& needsShadowPass, bool inInteraction
) {
    needsShadowPass = false;
    if (slotIdx < 0 || slotIdx >= kMaxShadowSlots || !gShadowsEnabled || lt.shadowDensity <= 0.0f) return false;
    auto& st = gShadowSlots[slotIdx];

    MVector emitDir(lt.dirFlags[0], lt.dirFlags[1], lt.dirFlags[2]);
    if (emitDir.length() < 1e-6) emitDir = MVector(0.0, -1.0, 0.0);
    emitDir.normalize();

    float pullBack = (lt.type == 3) ? std::max(lt.extra[0], lt.extra[1]) * 0.65f : 0.0f;
    MVector eyeVec(
        lt.posType[0] - emitDir.x * pullBack,
        lt.posType[1] - emitDir.y * pullBack,
        lt.posType[2] - emitDir.z * pullBack
    );
    float fovY = (lt.type == 2)
        ? std::clamp(2.0f * lt.coneOuterRad * 1.04f, 0.15f, 2.65f)
        : 2.28f; // ~131 deg for quad area light

    float dp = std::abs(static_cast<float>(eyeVec.x) - st.cachedPos[0])
             + std::abs(static_cast<float>(eyeVec.y) - st.cachedPos[1])
             + std::abs(static_cast<float>(eyeVec.z) - st.cachedPos[2]);
    float dd = std::abs(static_cast<float>(emitDir.x) - st.cachedDir[0])
             + std::abs(static_cast<float>(emitDir.y) - st.cachedDir[1])
             + std::abs(static_cast<float>(emitDir.z) - st.cachedDir[2]);
    bool lightMoved = (dp > 1e-4f) || (dd > 1e-5f) || (std::abs(fovY - st.cachedFov) > 1e-4f);
    bool changed = (st.cachedType != lt.type) || lightMoved || (st.cachedRes != res) || (st.cachedGeomGen != gSceneGeomGeneration);

    if (st.valid && st.targets.color && !changed) {
        st.params[3] = lt.shadowDensity;
        return true;
    }
    if (inInteraction && st.everRendered && st.targets.color && st.cachedType == lt.type && !lightMoved && st.cachedRes == res) {
        st.params[3] = lt.shadowDensity;
        return true;
    }

    MBoundingBox box;
    if (!computeSceneShadowBounds(box)) return false;

    MPoint mn = box.min();
    MPoint mx = box.max();
    double minDist = 1e30, maxDist = 0.0;
    for (int i = 0; i < 8; ++i) {
        MVector corner((i & 1) ? mx.x : mn.x, (i & 2) ? mx.y : mn.y, (i & 4) ? mx.z : mn.z);
        double d = (corner - eyeVec) * emitDir;
        minDist = std::min(minDist, d);
        maxDist = std::max(maxDist, d);
    }
    if (maxDist <= 0.1) return false;
    double nearP = std::max(0.5, std::min(maxDist * 0.01, std::max(0.5, minDist * 0.5)));
    if (lt.type == 3) nearP = std::max(0.5, static_cast<double>(pullBack) * 0.4);
    double farP = std::max(nearP + 10.0, maxDist * 1.06);

    MVector Z = -emitDir; // Camera looks down -Z
    MVector upRef = (std::abs(Z.y) < 0.99) ? MVector(0.0, 1.0, 0.0) : MVector(1.0, 0.0, 0.0);
    MVector X = upRef ^ Z;
    X.normalize();
    MVector Y = Z ^ X;
    Y.normalize();

    double v[4][4] = {
        { X.x, Y.x, Z.x, 0.0 },
        { X.y, Y.y, Z.y, 0.0 },
        { X.z, Y.z, Z.z, 0.0 },
        { -(eyeVec * X), -(eyeVec * Y), -(eyeVec * Z), 1.0 }
    };
    st.view = MMatrix(v);

    double f = 1.0 / std::tan(0.5 * static_cast<double>(fovY));
    double p[4][4] = {
        { f, 0.0, 0.0, 0.0 },
        { 0.0, f, 0.0, 0.0 },
        { 0.0, 0.0, -(farP + nearP) / (farP - nearP), -1.0 },
        { 0.0, 0.0, -(2.0 * farP * nearP) / (farP - nearP), 0.0 }
    };
    st.proj = MMatrix(p);
    st.viewProj = st.view * st.proj;
    st.isPersp = true;
    st.invFar = static_cast<float>(1.0 / farP);

    double midDist = std::max(nearP * 2.0, 0.45 * farP);
    double texelWorld = (2.0 * midDist * std::tan(0.5 * static_cast<double>(fovY))) / static_cast<double>(res);
    double biasMul = (lt.type == 3) ? 1.85 : 1.05;
    st.params[0] = static_cast<float>(std::max((lt.type == 3) ? 0.16 : 0.06, texelWorld * biasMul));
    st.params[1] = -static_cast<float>(farP); // negative -> perspective flag in shader
    st.params[2] = 1.0f / static_cast<float>(res);
    st.params[3] = lt.shadowDensity;

    if (!st.targets.ensure(res, slotIdx)) return false;

    st.cachedType = lt.type;
    st.cachedPos[0] = static_cast<float>(eyeVec.x);
    st.cachedPos[1] = static_cast<float>(eyeVec.y);
    st.cachedPos[2] = static_cast<float>(eyeVec.z);
    st.cachedDir[0] = static_cast<float>(emitDir.x);
    st.cachedDir[1] = static_cast<float>(emitDir.y);
    st.cachedDir[2] = static_cast<float>(emitDir.z);
    st.cachedFov = fovY;
    st.cachedRes = res;
    st.cachedGeomGen = gSceneGeomGeneration;
    st.valid = true;
    st.everRendered = true;
    needsShadowPass = true;
    return true;
}

static bool prepareDirectionalShadow(bool& needsShadowPass, bool inInteraction = false) {
    needsShadowPass = false;
    if (!gShadowsEnabled || gLightCount <= 0 || !gLights[0].castShadows || gLights[0].shadowDensity <= 0.0f) {
        return false;
    }
    return prepareOrthoShadowSlot(0, gLights[0].dirFlags, gLights[0].shadowDensity, gShadowRes, needsShadowPass, inInteraction);
}

static bool prepareSkyVisAtlas(bool& needsPass, bool inInteraction = false) {
    needsPass = false;
    if (!gShadowsEnabled || !gSkyDomeActive || !gSkyCastShadows) return false;
    if (gSkyVisValid && gSkyVisTargets.color && gSkyVisCachedGeomGen == gSceneGeomGeneration) {
        return true;
    }
    if (inInteraction && gSkyVisEverRendered && gSkyVisTargets.color) {
        return true;
    }

    MBoundingBox box;
    if (!computeSceneShadowBounds(box)) return false;
    if (!gSkyVisTargets.ensure()) return false;

    static const double kDirs[kSkyVisTiles][3] = {
        {  0.99,  0.14,  0.00 }, // 0: +X horizon
        {  0.70,  0.14,  0.70 }, // 1: +X+Z horizon
        {  0.00,  0.14,  0.99 }, // 2: +Z horizon
        { -0.70,  0.14,  0.70 }, // 3: -X+Z horizon
        { -0.99,  0.14,  0.00 }, // 4: -X horizon
        { -0.70,  0.14, -0.70 }, // 5: -X-Z horizon
        {  0.00,  0.14, -0.99 }, // 6: -Z horizon
        {  0.70,  0.14, -0.70 }, // 7: +X-Z horizon
        {  0.47,  0.74,  0.47 }, // 8: +X+Z upper
        { -0.47,  0.74,  0.47 }, // 9: -X+Z upper
        {  0.47,  0.74, -0.47 }, // 10: +X-Z upper
        { -0.47,  0.74, -0.47 }, // 11: -X-Z upper
        {  0.00,  1.00,  0.00 }, // 12: +Y zenith (roof)
        {  0.86, -0.42,  0.28 }, // 13: lower +X
        { -0.86, -0.42,  0.28 }, // 14: lower -X
        {  0.00, -0.42, -0.91 }, // 15: lower -Z
    };

    static const float kOmega[kSkyVisTiles] = {
        0.55f, 0.55f, 0.55f, 0.55f, 0.55f, 0.55f, 0.55f, 0.55f,
        0.785f, 0.785f, 0.785f, 0.785f,
        0.94f,
        1.36f, 1.36f, 1.36f
    };

    MPoint mn = box.min();
    MPoint mx = box.max();
    MPoint center = box.center();

    for (int k = 0; k < kSkyVisTiles; ++k) {
        MVector Z(kDirs[k][0], kDirs[k][1], kDirs[k][2]);
        Z.normalize();
        MVector upRef = (std::abs(Z.y) < 0.99) ? MVector(0.0, 1.0, 0.0) : MVector(1.0, 0.0, 0.0);
        MVector X = upRef ^ Z;
        X.normalize();
        MVector Y = Z ^ X;
        Y.normalize();

        double minX = 1e30, maxX = -1e30, minY = 1e30, maxY = -1e30, minZ = 1e30, maxZ = -1e30;
        for (int i = 0; i < 8; ++i) {
            MPoint corner((i & 1) ? mx.x : mn.x, (i & 2) ? mx.y : mn.y, (i & 4) ? mx.z : mn.z);
            MVector rel = corner - center;
            double lx = rel * X, ly = rel * Y, lz = rel * Z;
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
        gSkyVisView[k] = MMatrix(v);

        double l = -halfXY, r = halfXY, b = -halfXY, t = halfXY;
        double p[4][4] = {
            { 2.0 / (r - l), 0.0, 0.0, 0.0 },
            { 0.0, 2.0 / (t - b), 0.0, 0.0 },
            { 0.0, 0.0, -2.0 / (farP - nearP), 0.0 },
            { -(r + l) / (r - l), -(t + b) / (t - b), -(farP + nearP) / (farP - nearP), 1.0 }
        };
        gSkyVisProj[k] = MMatrix(p);
        gSkyVisVP[k] = gSkyVisView[k] * gSkyVisProj[k];

        float texelWorld = static_cast<float>((2.0 * halfXY) / static_cast<double>(kSkyVisTileRes));
        gSkyVisDirBias[k * 4 + 0] = static_cast<float>(Z.x);
        gSkyVisDirBias[k * 4 + 1] = static_cast<float>(Z.y);
        gSkyVisDirBias[k * 4 + 2] = static_cast<float>(Z.z);
        gSkyVisDirBias[k * 4 + 3] = texelWorld;

        gSkyVisRange[k * 4 + 0] = static_cast<float>(farP - nearP);
        gSkyVisRange[k * 4 + 1] = 1.0f / static_cast<float>(kSkyVisTileRes);
        gSkyVisRange[k * 4 + 2] = 1.0f / static_cast<float>(kSkyVisAtlasRes);
        gSkyVisRange[k * 4 + 3] = kOmega[k];
    }

    gSkyVisCachedGeomGen = gSceneGeomGeneration;
    gSkyVisValid = true;
    gSkyVisEverRendered = true;
    needsPass = true;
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
        int resolvedId = resolveVp2TexId(texId);
        if (resolvedId >= 0 && static_cast<size_t>(resolvedId) < gTextures.size() && gTextures[resolvedId].texture) {
            MTextureAssignment assign;
            assign.texture = gTextures[resolvedId].texture;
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
    if (p.toonMode == 2 && p.pbrMapsTexId >= 0) {
        bindTex(p.pbrMapsTexId, "projTexture", "hasPbrMapsTex");
        shader->setParameter("hasProjTexture", false);
    } else {
        bindTex(p.projTexId, "projTexture", "hasProjTexture");
        shader->setParameter("hasPbrMapsTex", false);
    }
    shader->setParameter("opacitySource", p.opacitySource);
    shader->setParameter("projTarget", p.projTarget);
    if (p.projTexId >= 0 && p.toonMode != 2) {
        shader->setParameter("projMatrix", p.projMatrix);
    }

    if (p.toonMode == 2) {
        shader->setParameter("pbrDiffuseRoughness", p.pbrDiffuseRoughness);
        shader->setParameter("pbrMetalness", p.pbrMetalness);
        shader->setParameter("pbrSpecIOR", p.pbrSpecIOR);
        shader->setParameter("pbrSubsurface", p.pbrSubsurface);
        shader->setParameter("pbrCoatWeight", p.pbrCoatWeight);
        shader->setParameter("pbrCoatRoughness", p.pbrCoatRoughness);
        shader->setParameter("pbrCoatIOR", p.pbrCoatIOR);
        shader->setParameter("pbrCoatColor", p.pbrCoatColor);
        shader->setParameter("pbrSheenWeight", p.pbrSheenWeight);
        shader->setParameter("pbrSheenRoughness", p.pbrSheenRoughness);
        shader->setParameter("pbrSheenColor", p.pbrSheenColor);
        shader->setParameter("pbrScalarOpacity", p.pbrScalarOpacity);
        shader->setParameter("pbrAlphaCutout", p.pbrAlphaCutout);
        shader->setParameter("normalStrength", p.normalStrength);
        bindTex(p.normalTexId, "normalTexture", "hasNormalTex");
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
        shader->setParameter("normalSampler", *gAnisoSampler);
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
    if (gCurrentSkyVisTile >= 0 && gCurrentSkyVisTile < kSkyVisTiles) {
        shader->setParameter("shadowViewProj", gSkyVisVP[gCurrentSkyVisTile]);
        shader->setParameter("shadowPassIsPersp", false);
        shader->setParameter("shadowPassInvFar", 1.0f);
    } else {
        int s = std::clamp(gCurrentShadowSlot, 0, kMaxShadowSlots - 1);
        shader->setParameter("shadowViewProj", gShadowSlots[s].viewProj);
        shader->setParameter("shadowPassIsPersp", gShadowSlots[s].isPersp);
        shader->setParameter("shadowPassInvFar", gShadowSlots[s].invFar);
    }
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

    static const char* kShdTexNames[kMaxShadowSlots] = {"shadowMapTex", "shadowMapTex1", "shadowMapTex2", "shadowMapTex3"};
    static const char* kShdVpNames[kMaxShadowSlots]  = {"shadowViewProj", "shadowViewProj1", "shadowViewProj2", "shadowViewProj3"};
    static const char* kShdParNames[kMaxShadowSlots] = {"shadowParams", "shadowParams1", "shadowParams2", "shadowParams3"};
    static const char* kShdEnNames[kMaxShadowSlots]  = {"shadowMapEnabled", "shadowMapEnabled1", "shadowMapEnabled2", "shadowMapEnabled3"};
    for (int s = 0; s < kMaxShadowSlots; ++s) {
        bool bindS = gShadowSlots[s].readyThisFrame && gShadowSlots[s].targets.color != nullptr;
        if (bindS) {
            MRenderTargetAssignment rtAssign;
            rtAssign.target = gShadowSlots[s].targets.color;
            bindS = static_cast<bool>(shader->setParameter(kShdTexNames[s], rtAssign));
            if (bindS) {
                shader->setParameter(kShdVpNames[s], gShadowSlots[s].viewProj);
                shader->setParameter(kShdParNames[s], gShadowSlots[s].params);
            }
        }
        shader->setParameter(kShdEnNames[s], bindS);
    }

    // PBR Multi-Light & SkyDome IBL uniforms (VP2 fallback shader supports up to kMaxVp2PbrLights)
    const int vp2LightCount = std::min(gPbrLightCount, kMaxVp2PbrLights);
    shader->setParameter("pbrLightCount", vp2LightCount);
    if (vp2LightCount > 0) {
        float posBuf[kMaxVp2PbrLights * 4] = {};
        float dirBuf[kMaxVp2PbrLights * 4] = {};
        float colBuf[kMaxVp2PbrLights * 4] = {};
        float extBuf[kMaxVp2PbrLights * 4] = {};
        float axUBuf[kMaxVp2PbrLights * 4] = {};
        float axVBuf[kMaxVp2PbrLights * 4] = {};
        for (int i = 0; i < vp2LightCount; ++i) {
            std::memcpy(posBuf + i * 4, gPbrLights[i].posType, 4 * sizeof(float));
            std::memcpy(dirBuf + i * 4, gPbrLights[i].dirFlags, 4 * sizeof(float));
            std::memcpy(colBuf + i * 4, gPbrLights[i].colorInt, 4 * sizeof(float));
            std::memcpy(extBuf + i * 4, gPbrLights[i].extra, 4 * sizeof(float));
            std::memcpy(axUBuf + i * 4, gPbrLights[i].axisU, 4 * sizeof(float));
            std::memcpy(axVBuf + i * 4, gPbrLights[i].axisV, 4 * sizeof(float));
            if (gPbrLights[i].type == 4) {
                // VP2 OpenGL fallback approximation: treat mesh light as an omnidirectional area sphere at its center
                posBuf[i * 4 + 3] = 1.0f;
                extBuf[i * 4 + 3] = gPbrLights[i].meshLightRadius;
                bool isNorm = ((static_cast<int>(gPbrLights[i].dirFlags[3] + 0.5f) & 4) != 0);
                if (!isNorm) {
                    float a = std::max(gPbrLights[i].extra[3], 1e-4f);
                    colBuf[i * 4 + 0] *= a;
                    colBuf[i * 4 + 1] *= a;
                    colBuf[i * 4 + 2] *= a;
                }
            }
        }
        shader->setArrayParameter("pbrLightPosType", posBuf, kMaxVp2PbrLights);
        shader->setArrayParameter("pbrLightDirFlags", dirBuf, kMaxVp2PbrLights);
        shader->setArrayParameter("pbrLightColorInt", colBuf, kMaxVp2PbrLights);
        shader->setArrayParameter("pbrLightExtra", extBuf, kMaxVp2PbrLights);
        shader->setArrayParameter("pbrLightAxisU", axUBuf, kMaxVp2PbrLights);
        shader->setArrayParameter("pbrLightAxisV", axVBuf, kMaxVp2PbrLights);
    }

    bool bindSky = gSkyDomeActive;
    if (bindSky) {
        shader->setParameter("skyInvRot", gSkyInvRot);
        shader->setParameter("skyParams", gSkyParams);
        shader->setParameter("skyColorTint", gSkyColorTint);
        shader->setArrayParameter("skySH", gSkySH, 9);
        if (gSkyEnvTexId >= 0 && static_cast<size_t>(gSkyEnvTexId) < gTextures.size() && gTextures[gSkyEnvTexId].texture) {
            MTextureAssignment skyAssign;
            skyAssign.texture = gTextures[gSkyEnvTexId].texture;
            shader->setParameter("skyEnvTex", skyAssign);
        }
    }
    shader->setParameter("hasSkyDome", bindSky);

    bool bindSkyVis = bindSky && gSkyVisReadyThisFrame && gSkyVisTargets.color != nullptr;
    if (bindSkyVis) {
        MRenderTargetAssignment visAssign;
        visAssign.target = gSkyVisTargets.color;
        bindSkyVis = static_cast<bool>(shader->setParameter("skyVisTex", visAssign));
        if (bindSkyVis) {
            shader->setArrayParameter("skyVisVP", gSkyVisVP, kSkyVisTiles);
            shader->setArrayParameter("skyVisDirBias", gSkyVisDirBias, kSkyVisTiles);
            shader->setArrayParameter("skyVisRange", gSkyVisRange, kSkyVisTiles);
        }
    }
    shader->setParameter("skyVisEnabled", bindSkyVis);
}

// Single-pass ToonScenePass preDraw: resolves bucket in O(1) per MRenderItemList
static void toonSinglePreDraw(MDrawContext& context, const MRenderItemList& items, MShaderInstance* shader) {
    if (!shader) return;

    bool paramsDirty = false;
    if (gLastFrameLightBound != gFrameCounter) {
        bindFrameUniforms(context, shader);
        gLastFrameLightBound = gFrameCounter;
        gLastPassAllowedValid = false;
        paramsDirty = true;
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
    if (allowed && gRtxActiveThisFrame && gActiveBuckets[bucketIdx]->params.toonMode == 2) {
        allowed = false;
    }
    if (allowed && gActiveBuckets[bucketIdx]->params.isTransparent != gTransparentPassActive) {
        allowed = false;
    }
    if (allowed && bucketIdx != gLastBoundBucket) {
        bindMaterialUniforms(shader, gActiveBuckets[bucketIdx]->params);
        gLastBoundBucket = bucketIdx;
        paramsDirty = true;
    }
    if (!gLastPassAllowedValid || allowed != gLastPassAllowed) {
        shader->setParameter("passAllowed", allowed);
        gLastPassAllowed = allowed;
        gLastPassAllowedValid = true;
        paramsDirty = true;
    }
    if (paramsDirty) {
        shader->updateParameters(context);
    }

    auto stateMgr = context.getStateManager();
    if (!stateMgr) return;
    gStateStack.push_back({stateMgr->getBlendState(), nullptr, stateMgr->getDepthStencilState()});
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
    if (prev.blend) { stateMgr->setBlendState(prev.blend); MStateManager::releaseBlendState(prev.blend); }
    if (prev.raster) { stateMgr->setRasterizerState(prev.raster); MStateManager::releaseRasterizerState(prev.raster); }
    if (prev.depth) { stateMgr->setDepthStencilState(prev.depth); MStateManager::releaseDepthStencilState(prev.depth); }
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
        if (gUploadedMatRev != gMaterialRevision) {
            bool activeAllPbr = !gActiveBuckets.empty();
            for (const auto& ab : gActiveBuckets) {
                if (ab && ab->params.toonMode != 2) { activeAllPbr = false; break; }
            }
            if (!(gRtxEnabled && activeAllPbr)) {
                uploadTextures();
            }
            if (gForceMultiPass) {
                for (size_t i = 0; i < gActiveBuckets.size() && i < gMultiShaders.size(); ++i) {
                    if (gMultiShaders[i] && gActiveBuckets[i]) {
                        bindMaterialUniforms(gMultiShaders[i], gActiveBuckets[i]->params);
                    }
                }
            }
            gLastBoundBucket = -2;
            gUploadedMatRev = gMaterialRevision;
        }
        return true;
    }
    bool pendingAllPbr = !gPendingBuckets.empty();
    for (const auto& pb : gPendingBuckets) {
        if (pb && pb->params.toonMode != 2) { pendingAllPbr = false; break; }
    }
    // Skip heavy Maya VP2 MTexture + mipmap generation when pure-PBR scene uses DXR 1.1 RTX!
    if (!(gRtxEnabled && pendingAllPbr)) {
        uploadTextures();
    }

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
    gActiveAiToonAllObjects.clear();
    gActiveAiToonOpaqueObjects.clear();
    gActiveAiToonTransparentObjects.clear();
    gShadowCasterObjects.clear();
    gHasOpaqueToon = false;
    gHasTransparentToon = false;
    gHasMultiShaderOpaque = false;
    gHasMultiShaderTransparent = false;
    gHasAiToonOpaque = false;
    gHasAiToonTransparent = false;
    gHasAiToonMultiOpaque = false;
    gHasAiToonMultiTransparent = false;
    gHasPbrBuckets = false;
    gHasAiToonBuckets = false;
    for (auto& pending : gPendingBuckets) {
        if (!pending) continue;
        auto active = std::make_unique<ToonBucket>();
        active->name = pending->name;
        active->params = pending->params;
        active->selection = pending->selection;
        active->hasPartialFaces = pending->hasPartialFaces;
        if (active->params.toonMode == 2) gHasPbrBuckets = true;
        else gHasAiToonBuckets = true;
        gActiveBuckets.push_back(std::move(active));
    }
    auto castsShadowMesh = [](const MDagPath& p) -> bool {
        MStatus st;
        MFnDependencyNode fn(p.node(), &st);
        if (!st) return true;
        MPlug pl = fn.findPlug("castsShadows", true, &st);
        return (!st) || pl.asBool();
    };
    gActiveMeshMap = gPendingMeshMap;
    gActiveToonObjects.clear();
    for (const auto& kv : gActiveMeshMap) {
        const auto& entry = kv.second;
        if (!entry.dagPath.isValid()) continue;
        if (entry.fullBucket >= 0 && static_cast<size_t>(entry.fullBucket) < gActiveBuckets.size()) {
            const auto& bp = gActiveBuckets[entry.fullBucket]->params;
            bool isTrans = bp.isTransparent;
            bool isAiToon = (bp.toonMode != 2);
            gActiveToonObjects.add(entry.dagPath, MObject::kNullObj, true);
            if (isAiToon) {
                gActiveAiToonAllObjects.add(entry.dagPath, MObject::kNullObj, true);
            }
            if (isTrans) {
                gActiveTransparentToonObjects.add(entry.dagPath, MObject::kNullObj, true);
                gHasTransparentToon = true;
                if (isAiToon) {
                    gActiveAiToonTransparentObjects.add(entry.dagPath, MObject::kNullObj, true);
                    gHasAiToonTransparent = true;
                }
            } else {
                gActiveOpaqueToonObjects.add(entry.dagPath, MObject::kNullObj, true);
                if (isAiToon) {
                    gActiveAiToonOpaqueObjects.add(entry.dagPath, MObject::kNullObj, true);
                    gHasAiToonOpaque = true;
                }
                if (castsShadowMesh(entry.dagPath)) {
                    gShadowCasterObjects.add(entry.dagPath, MObject::kNullObj, true);
                }
                gHasOpaqueToon = true;
            }
        } else if (!entry.partialBuckets.empty()) {
            bool anyOpaque = false;
            bool anyTrans = false;
            bool anyAiOpaque = false;
            bool anyAiTrans = false;
            for (const auto& pb : entry.partialBuckets) {
                if (pb.bucketIdx >= 0 && static_cast<size_t>(pb.bucketIdx) < gActiveBuckets.size()) {
                    const auto& bp = gActiveBuckets[pb.bucketIdx]->params;
                    if (bp.isTransparent) {
                        anyTrans = true;
                        if (bp.toonMode != 2) anyAiTrans = true;
                    } else {
                        anyOpaque = true;
                        if (bp.toonMode != 2) anyAiOpaque = true;
                    }
                }
            }
            if (anyOpaque) {
                gHasMultiShaderOpaque = true;
                if (anyAiOpaque) gHasAiToonMultiOpaque = true;
                if (castsShadowMesh(entry.dagPath)) {
                    gShadowCasterObjects.add(entry.dagPath, MObject::kNullObj, true);
                }
            }
            if (anyTrans) {
                gHasMultiShaderTransparent = true;
                if (anyAiTrans) gHasAiToonMultiTransparent = true;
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
        for (unsigned i = 0; i < gNonToonObjects.length(); ++i) {
            MDagPath dp;
            if (gNonToonObjects.getDagPath(i, dp) && dp.isValid() && castsShadowMesh(dp) && !isLegacyMeshLightPath(dp)) {
                gShadowCasterObjects.add(dp, MObject::kNullObj, true);
            }
        }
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
    gUploadedMatRev = gMaterialRevision;
    return true;
}

// --- MSceneRender Operations ---

// Per-frame Isolate Select cache: Maya MSceneRender::objectSetOverride() replaces the viewport's
// Isolate Select filter, so every pass that overrides objectSetOverride() MUST intersect with
// the active panel's filteredObjectList!
static bool gFrameIsoActive = false;
static std::unordered_set<unsigned long long> gFrameIsoKeys;
static bool gPrevLinesIsoActive = false;
static uint64_t gPrevLinesIsoHash = 0ull;
static std::string gPrevLinesIsoPanel;
static MSelectionList gIsoNonToonObjects;
static MSelectionList gIsoToonObjects;
static MSelectionList gIsoOpaqueToonObjects;
static MSelectionList gIsoTransparentToonObjects;
static MSelectionList gIsoAiToonAllObjects;
static MSelectionList gIsoAiToonOpaqueObjects;
static MSelectionList gIsoAiToonTransparentObjects;
static MSelectionList gIsoShadowCasterObjects;
static std::vector<MSelectionList> gIsoBucketSelections;

static uint64_t computeIsoKeyHash(bool isoActive, const std::unordered_set<unsigned long long>& isoKeys) {
    if (!isoActive) return 0x517cc1b727220a95ULL;
    auto mix = [](uint64_t h, uint64_t v) -> uint64_t {
        v ^= v >> 33;
        v *= 0xff51afd7ed558ccdULL;
        v ^= v >> 33;
        v *= 0xc4ceb9fe1a85ec53ULL;
        v ^= v >> 33;
        return h ^ v;
    };
    uint64_t h = mix(0x9e3779b97f4a7c15ULL, static_cast<uint64_t>(isoKeys.size()) + 1ULL);
    uint64_t sum = 0ull;
    uint64_t xsum = 0ull;
    for (unsigned long long ik : isoKeys) {
        uint64_t m = mix(0xbf58476d1ce4e5b9ULL, ik);
        sum += m;
        xsum ^= m;
    }
    h = mix(h, sum);
    h = mix(h, xsum);
    return h;
}

static bool isHypershadeOrSwatchPanelName(const MString& name) {
    if (name.length() == 0) return false;
    std::string s(name.asChar());
    return (s.find("hyperShade") != std::string::npos)
        || (s.find("HyperShade") != std::string::npos)
        || (s.find("MaterialViewer") != std::string::npos)
        || (s.find("shaderBall") != std::string::npos);
}

// Resolve the true scene M3dView for a render override invocation.
// In Maya 2025, MFrameContext::renderingDestination() can sporadically report "hyperShadePanel1"
// or an offscreen target even while rendering modelPanel4 (or during offscreen playblast).
// Always prefer setup()'s explicit destination if it is a valid modelPanel, then try
// frameCtx's destination, then modelEditor lookup (ignoring Hypershade), and finally active3dView().
static bool resolveM3dViewForDestination(
    const MString& setupDest,
    const MFrameContext* frameCtx,
    M3dView& outView,
    MString& outPanelName,
    bool& outIsModelPanel
) {
    outPanelName = setupDest;
    outIsModelPanel = false;
    if (setupDest.length() > 0 && !isHypershadeOrSwatchPanelName(setupDest)) {
        if (M3dView::getM3dViewFromModelPanel(setupDest, outView)) {
            outPanelName = setupDest;
            outIsModelPanel = true;
            return true;
        }
    }
    MString ctxDest;
    if (frameCtx) {
        MString d;
        if (frameCtx->renderingDestination(d) == MFrameContext::k3dViewport && d.length() > 0) {
            ctxDest = d;
            if (!isHypershadeOrSwatchPanelName(d) && M3dView::getM3dViewFromModelPanel(d, outView)) {
                outPanelName = d;
                outIsModelPanel = true;
                return true;
            }
        }
    }
    if (setupDest.length() > 0 && !isHypershadeOrSwatchPanelName(setupDest)) {
        if (M3dView::getM3dViewFromModelEditor(setupDest, outView)) {
            outPanelName = setupDest;
            return true;
        }
    }
    if (ctxDest.length() > 0 && !isHypershadeOrSwatchPanelName(ctxDest)) {
        if (M3dView::getM3dViewFromModelEditor(ctxDest, outView)) {
            outPanelName = ctxDest;
            return true;
        }
    }
    MStatus st;
    M3dView activeView = M3dView::active3dView(&st);
    if (st) {
        outView = activeView;
        if (outPanelName.length() == 0 || isHypershadeOrSwatchPanelName(outPanelName)) {
            MString focPanel;
            if (MGlobal::executeCommand("getPanel -withFocus", focPanel, false, false) &&
                focPanel.length() > 0 && !isHypershadeOrSwatchPanelName(focPanel)) {
                M3dView fv;
                if (M3dView::getM3dViewFromModelPanel(focPanel, fv)) {
                    outPanelName = focPanel;
                    outIsModelPanel = true;
                }
            }
        }
        return true;
    }
    return false;
}

static void buildIsoKeySet(const MSelectionList& isoList, std::unordered_set<unsigned long long>& outKeys) {
    outKeys.clear();
    const unsigned n = isoList.length();
    if (n == 0u) return;
    outKeys.reserve(static_cast<size_t>(n) * 2u);
    for (unsigned i = 0; i < n; ++i) {
        MDagPath dp;
        MObject comp;
        if (isoList.getDagPath(i, dp, comp) && dp.isValid()) {
            outKeys.insert(dagPathKey(dp));
        }
    }
}

static bool isPathInIsoKeys(const MDagPath& path, const std::unordered_set<unsigned long long>& isoKeys) {
    if (isoKeys.empty()) return false;
    MDagPath cur = path;
    while (cur.length() > 0) {
        if (isoKeys.count(dagPathKey(cur)) > 0) return true;
        if (!cur.pop()) break;
    }
    return false;
}

static void filterSelectionListByIso(
    const MSelectionList& src,
    MSelectionList& dst,
    const std::unordered_set<unsigned long long>& isoKeys
) {
    dst.clear();
    const unsigned n = src.length();
    for (unsigned i = 0; i < n; ++i) {
        MDagPath dp;
        MObject comp;
        if (src.getDagPath(i, dp, comp) && dp.isValid() && isPathInIsoKeys(dp, isoKeys)) {
            dst.add(dp, comp, true);
        }
    }
}

class ShadowDepthPass : public MSceneRender {
public:
    int slotIdx = 0;
    MCameraOverride lightCam;
    explicit ShadowDepthPass(int idx = 0)
        : MSceneRender(MString("ReaPencil_toon_shadow_") + idx), slotIdx(idx) {}

    void preRender() override {
        gCurrentSkyVisTile = -1;
        gCurrentShadowSlot = slotIdx;
        ++gShadowRenders;
    }
    const MCameraOverride* cameraOverride() override { return &lightCam; }
    MRenderTarget* const* targetOverrideList(unsigned& count) override {
        count = 2;
        return gShadowSlots[slotIdx].targets.list;
    }
    MSceneFilterOption renderFilterOverride() override { return kRenderShadedItems; }
    const MSelectionList* objectSetOverride() override {
        if (gFrameIsoActive) return &gIsoShadowCasterObjects;
        return gShadowCasterObjects.length() > 0 ? &gShadowCasterObjects : nullptr;
    }
    MUint64 getObjectTypeExclusions() override {
        if (gFrameIsoActive && gIsoShadowCasterObjects.length() == 0) return kExcludeAll;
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

class SkyVisDepthPass : public MSceneRender {
public:
    int tileIdx = 0;
    MCameraOverride lightCam;
    MFloatPoint vpRect;
    explicit SkyVisDepthPass(int idx = 0)
        : MSceneRender(MString("ReaPencil_sky_vis_") + idx),
          tileIdx(idx),
          vpRect(static_cast<float>(idx & 3) * 0.25f, static_cast<float>(idx >> 2) * 0.25f, 0.25f, 0.25f) {}

    void preRender() override {
        gCurrentSkyVisTile = tileIdx;
    }
    void postRender() override {
        gCurrentSkyVisTile = -1;
    }
    const MCameraOverride* cameraOverride() override { return &lightCam; }
    const MFloatPoint* viewportRectangleOverride() override { return &vpRect; }
    MRenderTarget* const* targetOverrideList(unsigned& count) override {
        count = 2;
        return gSkyVisTargets.list;
    }
    MSceneFilterOption renderFilterOverride() override { return kRenderShadedItems; }
    const MSelectionList* objectSetOverride() override {
        if (gFrameIsoActive) return &gIsoShadowCasterObjects;
        return gShadowCasterObjects.length() > 0 ? &gShadowCasterObjects : nullptr;
    }
    MUint64 getObjectTypeExclusions() override {
        if (gFrameIsoActive && gIsoShadowCasterObjects.length() == 0) return kExcludeAll;
        return kExcludeNurbsCurves | kExcludeLocators | kExcludeJoints | kExcludeCameras | kExcludeLights;
    }
    const MShaderInstance* shaderOverride() override { return gShadowShader; }
    MClearOperation& clearOperation() override {
        if (tileIdx == 0) {
            float white[4] = {1.0f, 1.0f, 1.0f, 1.0f};
            mClearOperation.setMask(MClearOperation::kClearAll);
            mClearOperation.setClearColor(white);
            mClearOperation.setClearGradient(false);
            mClearOperation.setOverridesColors(true);
            mClearOperation.setClearDepth(1.0f);
        } else {
            mClearOperation.setMask(MClearOperation::kClearNone);
        }
        return mClearOperation;
    }
};

class StandardScenePass : public MSceneRender {
public:
    bool shadedOnly = false;
    bool forceDefaultMat = false;
    unsigned int cachedDispStyle = 0;
    explicit StandardScenePass(const MString& name, bool shaded = false, bool defaultMat = false)
        : MSceneRender(name), shadedOnly(shaded), forceDefaultMat(defaultMat) {}
    MSceneFilterOption renderFilterOverride() override {
        return shadedOnly ? kRenderShadedItems : kRenderAllItems;
    }
    MDisplayMode displayModeOverride() override {
        if (!forceDefaultMat) return kNoDisplayModeOverride;
        unsigned int m = (cachedDispStyle & MFrameContext::kFlatShaded)
            ? static_cast<unsigned int>(kFlatShaded)
            : static_cast<unsigned int>(kShaded);
        if (cachedDispStyle & MFrameContext::kWireFrame) {
            m |= static_cast<unsigned int>(kWireFrame);
        }
        m |= static_cast<unsigned int>(kDefaultMaterial);
        return static_cast<MDisplayMode>(m);
    }
    MClearOperation& clearOperation() override { return mClearOperation; }
};

class BaseNonToonPass : public MSceneRender {
public:
    BaseNonToonPass() : MSceneRender("ReaPencil_toon_base") {}
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }
    void preRender() override {
        gFrameProf.basePre = std::chrono::steady_clock::now();
    }
    void postRender() override {
        gFrameProf.basePassMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - gFrameProf.basePre).count();
    }
    MSceneFilterOption renderFilterOverride() override { return kRenderShadedItems; }
    const MSelectionList* objectSetOverride() override {
        return gFrameIsoActive ? &gIsoNonToonObjects : &gNonToonObjects;
    }
    MUint64 getObjectTypeExclusions() override {
        bool hasAny = gFrameIsoActive ? (gIsoNonToonObjects.length() > 0) : gHasNonToonObjects;
        return hasAny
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
        gFrameProf.toonPre = std::chrono::steady_clock::now();
        gTransparentPassActive = false;
        gLastBoundBucket = -2;
        gLastFrameLightBound = ~0u;
    }
    void postRender() override {
        gFrameProf.toonPassMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - gFrameProf.toonPre).count();
    }
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }
    MSceneFilterOption renderFilterOverride() override { return kRenderShadedItems; }
    const MSelectionList* objectSetOverride() override {
        if (gRtxActiveThisFrame) {
            if (gFrameIsoActive) return gHasAiToonTransparent ? &gIsoAiToonOpaqueObjects : &gIsoAiToonAllObjects;
            return gHasAiToonTransparent ? &gActiveAiToonOpaqueObjects : &gActiveAiToonAllObjects;
        }
        if (gFrameIsoActive) return gHasTransparentToon ? &gIsoOpaqueToonObjects : &gIsoToonObjects;
        return gHasTransparentToon ? &gActiveOpaqueToonObjects : &gActiveToonObjects;
    }
    MUint64 getObjectTypeExclusions() override {
        bool hasAny = gRtxActiveThisFrame ? gHasAiToonOpaque : gHasOpaqueToon;
        if (gFrameIsoActive) {
            const auto& lst = gRtxActiveThisFrame
                ? (gHasAiToonTransparent ? gIsoAiToonOpaqueObjects : gIsoAiToonAllObjects)
                : (gHasTransparentToon ? gIsoOpaqueToonObjects : gIsoToonObjects);
            hasAny = hasAny && (lst.length() > 0);
        }
        return hasAny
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
        gFrameProf.transPre = std::chrono::steady_clock::now();
        gTransparentPassActive = true;
        gLastBoundBucket = -2;
        gLastFrameLightBound = ~0u;
    }
    void postRender() override {
        gTransparentPassActive = false;
        gFrameProf.transPassMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - gFrameProf.transPre).count();
    }
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }
    MSceneFilterOption renderFilterOverride() override { return kRenderShadedItems; }
    const MSelectionList* objectSetOverride() override {
        if (gRtxActiveThisFrame) {
            return gFrameIsoActive ? &gIsoAiToonTransparentObjects : &gActiveAiToonTransparentObjects;
        }
        return gFrameIsoActive ? &gIsoTransparentToonObjects : &gActiveTransparentToonObjects;
    }
    MUint64 getObjectTypeExclusions() override {
        bool hasAny = gRtxActiveThisFrame
            ? (gHasAiToonTransparent && (!gFrameIsoActive || gIsoAiToonTransparentObjects.length() > 0))
            : (gHasTransparentToon && (!gFrameIsoActive || gIsoTransparentToonObjects.length() > 0));
        return hasAny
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
        if (gFrameIsoActive && bucketIndex < gIsoBucketSelections.size()) return &gIsoBucketSelections[bucketIndex];
        return bucketIndex < gActiveBuckets.size() ? &gActiveBuckets[bucketIndex]->selection : nullptr;
    }
    MUint64 getObjectTypeExclusions() override {
        if (gFrameIsoActive && (bucketIndex >= gIsoBucketSelections.size() || gIsoBucketSelections[bucketIndex].length() == 0)) {
            return kExcludeAll;
        }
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
    if (gFrameIsoActive) {
        return isPathInIsoKeys(path, gFrameIsoKeys);
    }
    std::unordered_set<unsigned long long> tmpKeys;
    buildIsoKeySet(isoList, tmpKeys);
    return isPathInIsoKeys(path, tmpKeys);
}

static bool isEntryVolumeMesh(const MeshMaterialLookup& entry) {
    auto isVolBucket = [](int bi) -> bool {
        return bi >= 0 && static_cast<size_t>(bi) < gActiveBuckets.size() &&
               gActiveBuckets[static_cast<size_t>(bi)] &&
               gActiveBuckets[static_cast<size_t>(bi)]->params.pbrIsVolume;
    };
    if (isVolBucket(entry.fullBucket)) return true;
    for (const auto& pb : entry.partialBuckets) {
        if (isVolBucket(pb.bucketIdx)) return true;
    }
    return false;
}

static bool isDagPathVolumeMesh(const MDagPath& path) {
    auto it = gActiveMeshMap.find(dagPathKey(path));
    return (it != gActiveMeshMap.end()) && isEntryVolumeMesh(it->second);
}

// Full Maya viewport shaded visibility check:
// honors Ctrl+H (visibility), lodVisibility, Display Layer V=off (drawOverride),
// direct Drawing Overrides, Display Layer Template (T), and Shading-off wireframe layers!
// For aiStandardVolume meshes, allowWireframe=true honors Arnold behavior where artists set
// overrideShading=False / Template so fog cubes stay wireframe in VP2 while still rendering!
static bool isDagPathShadedVisible(const MDagPath& path, bool allowWireframe = false) {
    if (!path.isValid() || !path.isVisible()) return false;
    MDagPath cur = path;
    MStatus st;
    while (cur.length() > 0) {
        MFnDependencyNode fn(cur.node(), &st);
        if (st && readBoolPlug(fn, "overrideEnabled", false)) {
            if (!readBoolPlug(fn, "overrideVisibility", true)) return false;
            if (!allowWireframe) {
                if (!readBoolPlug(fn, "overrideShading", true)) return false;
                MPlug dtPlug = fn.findPlug("overrideDisplayType", true, &st);
                if (st && dtPlug.asInt() == 1) return false; // 1 = Template (wireframe only)
            }
        }
        if (!cur.pop()) break;
    }
    return true;
}

static bool refreshQuadDrawState() {
    gQuadDrawCheckedOnce = true;
    MString ctxName;
    MStatus st = MGlobal::executeCommand("currentCtx", ctxName, false, false);
    bool active = false;
    bool modelingTool = false;
    if (st && ctxName.length() > 0) {
        std::string s = ctxName.asChar();
        for (char& ch : s) ch = static_cast<char>(std::tolower(static_cast<unsigned char>(ch)));
        if (s.find("quaddraw") != std::string::npos || s.find("quadraw") != std::string::npos) {
            active = true;
        }
        if (s.find("multicut") != std::string::npos ||
            s.find("polysplit") != std::string::npos ||
            s.find("edgeloop") != std::string::npos ||
            s.find("targetweld") != std::string::npos ||
            s.find("nexconnect") != std::string::npos ||
            s.find("polyappend") != std::string::npos ||
            s.find("polycut") != std::string::npos ||
            s.find("slideedge") != std::string::npos ||
            s.find("polyextrude") != std::string::npos ||
            s.find("polybevel") != std::string::npos ||
            s.find("polycreate") != std::string::npos ||
            s.find("sculptmesh") != std::string::npos ||
            s.find("dr_mtk") != std::string::npos ||
            s.find("nexctx") != std::string::npos) {
            modelingTool = true;
        }
    }
    bool changed = (gQuadDrawActive != active) || (gModelingToolActive != modelingTool);
    gQuadDrawActive = active;
    gModelingToolActive = modelingTool;
    return changed;
}

static bool gToolCheckPending = false;
static bool gPanelsRescanPending = false;
static bool gSuspendedReleasePending = false;
static bool gPanelEventsFlushScheduled = false;

static void scheduleCppPanelEventsFlush() {
    if (MGlobal::mayaState() != MGlobal::kInteractive) return;
    if (gPanelEventsFlushScheduled) return;
    gPanelEventsFlushScheduled = true;
    MGlobal::executePythonCommandOnIdle(
        "import reatoon.toon_viewport as _tv; _tv._flush_cpp_panel_events()",
        false
    );
}

static void onToolChangedCallback(void*) {
    // NEVER call MGlobal::executeCommand() synchronously inside Maya UI/event callbacks:
    // doing so clobbers MPxCommand::setResult() of the active MEL command on the stack!
    gToolCheckPending = true;
    scheduleCppPanelEventsFlush();
}

// Per-panel ReaPencil Preview <-> Use All Lights UX state:
//   - Switching a viewport into ReaPencil Preview automatically enables "Use All Lights" (displayLights="all").
//   - Turning "Use All Lights" OFF keeps the viewport's Renderer on "ReaPencil Preview" while switching the
//     shading pass to fast native Viewport 2.0 (stdScene) and keeping ReaPencil Line Preview outlines visible!
//     Panels in this paused-lighting state are tracked in gSuspendedReaPencilPanels so RTX timers/FG stay idle
//     and turning "Use All Lights" back ON immediately resumes RTX / aiToon shading.
//   - gLightsOffMode:
//       0 = Free VRAM (VP2 shading + Line Preview + release RTX/aiToon GPU VRAM when no lit panel needs it)
//       1 = Instant Resume (VP2 shading + Line Preview + keep RTX/aiToon GPU cache hot for instant resume)
struct PanelWatchCallbacks {
    MCallbackId overrideChanged = 0;
    MCallbackId destroyed = 0;
};
static std::unordered_map<std::string, PanelWatchCallbacks> gPanelWatchCallbacks;
static std::unordered_set<std::string> gAutoLitPanels;
static std::unordered_map<std::string, std::chrono::steady_clock::time_point> gAutoLitPendingPanels;
static std::unordered_set<std::string> gSuspendedReaPencilPanels;
static std::vector<MCallbackId> gPanelDiscoveryCbIds;
static int gLightsOffMode = 1;
static bool gInAutoLightCmd = false;
static bool gInAutoToggleSwitch = false;

static std::string escapeMelString(const std::string& src) {
    std::string safe;
    safe.reserve(src.size());
    for (char ch : src) {
        if (ch == '"' || ch == '\\') safe.push_back('\\');
        safe.push_back(ch);
    }
    return safe;
}

static std::string buildAutoUseAllLightsMel(const std::string& panelName) {
    const std::string safe = escapeMelString(panelName);
    return
        "if (`modelPanel -ex \"" + safe + "\"`) { "
        "if (`modelEditor -q -rendererOverrideName \"" + safe + "\"` == \"" + std::string(kOverrideName) + "\") { "
        "if (`modelEditor -q -displayLights \"" + safe + "\"` != \"all\") { "
        "modelEditor -e -displayLights \"all\" \"" + safe + "\"; "
        "} } }";
}

static void scheduleAutoUseAllLights(const std::string& panelName) {
    if (panelName.empty() || MGlobal::mayaState() != MGlobal::kInteractive) return;
    MGlobal::executeCommandOnIdle(MString(buildAutoUseAllLightsMel(panelName).c_str()));
}

static bool applyAutoUseAllLightsNow(const std::string& panelName) {
    if (panelName.empty() || MGlobal::mayaState() != MGlobal::kInteractive || gInAutoLightCmd) return false;
    gInAutoLightCmd = true;
    MStatus st = MGlobal::executeCommand(MString(buildAutoUseAllLightsMel(panelName).c_str()), false, false);
    gInAutoLightCmd = false;
    return st == MS::kSuccess;
}

static std::string queryPanelOverrideName(const std::string& panelName) {
    if (panelName.empty() || MGlobal::mayaState() != MGlobal::kInteractive) return "";
    const std::string safe = escapeMelString(panelName);
    MString res;
    std::string mel = "if (`modelPanel -ex \"" + safe + "\"`) modelEditor -q -rendererOverrideName \"" + safe + "\";";
    if (MGlobal::executeCommand(MString(mel.c_str()), res, false, false)) {
        return std::string(res.asChar());
    }
    return "";
}

static bool anyPanelUsesReaPencil() {
    if (MGlobal::mayaState() != MGlobal::kInteractive) return false;
    MStringArray panels;
    if (!MGlobal::executeCommand("getPanel -type modelPanel", panels, false, false)) return false;
    for (unsigned i = 0; i < panels.length(); ++i) {
        if (panels[i].length() > 0 && queryPanelOverrideName(panels[i].asChar()) == kOverrideName) {
            return true;
        }
    }
    return false;
}

static bool switchPanelOverrideNow(const std::string& panelName, const char* overrideName) {
    if (panelName.empty() || MGlobal::mayaState() != MGlobal::kInteractive || gInAutoToggleSwitch) return false;
    const std::string safe = escapeMelString(panelName);
    const std::string ov = overrideName ? overrideName : "";
    std::string mel =
        "if (`modelPanel -ex \"" + safe + "\"`) { "
        "if (`modelEditor -q -rendererOverrideName \"" + safe + "\"` != \"" + ov + "\") { "
        "modelEditor -e -rendererOverrideName \"" + ov + "\" \"" + safe + "\"; "
        "} }";
    gInAutoToggleSwitch = true;
    MStatus st = MGlobal::executeCommand(MString(mel.c_str()), false, false);
    gInAutoToggleSwitch = false;
    return st == MS::kSuccess;
}

static void onPanelOverrideChanged(
    const MString& panelName,
    const MString& oldOverride,
    const MString& newOverride,
    void*
) {
    if (gInAutoToggleSwitch) return;
    const std::string p(panelName.asChar());
    if (p.empty()) return;
    if (newOverride == kOverrideName) {
        gSuspendedReaPencilPanels.erase(p);
        if (oldOverride != kOverrideName) {
            gAutoLitPanels.insert(p);
            bool alreadyAll = false;
            M3dView view;
            M3dView::LightingMode lm = M3dView::kLightDefault;
            if (M3dView::getM3dViewFromModelPanel(panelName, view) && view.getLightingMode(lm)) {
                alreadyAll = (lm == M3dView::kLightAll);
            }
            if (!alreadyAll) {
                // Always defer MEL modelEditor edit to idle so we never clobber an active MEL command result!
                gAutoLitPendingPanels[p] = std::chrono::steady_clock::now();
                scheduleAutoUseAllLights(p);
            } else {
                gAutoLitPendingPanels.erase(p);
            }
        }
    } else {
        gAutoLitPanels.erase(p);
        gAutoLitPendingPanels.erase(p);
        gSuspendedReaPencilPanels.erase(p);
    }
}

static bool anyLitReaPencilPanel() {
    if (MGlobal::mayaState() != MGlobal::kInteractive) return false;
    MStringArray panels;
    if (!MGlobal::executeCommand("getPanel -type modelPanel", panels, false, false)) return false;
    for (unsigned i = 0; i < panels.length(); ++i) {
        if (panels[i].length() == 0) continue;
        const std::string p(panels[i].asChar());
        if (queryPanelOverrideName(p) == kOverrideName &&
            gSuspendedReaPencilPanels.find(p) == gSuspendedReaPencilPanels.end()) {
            return true;
        }
    }
    return false;
}

static void onModelEditorChangedCallback(void*) {
    if (gInAutoToggleSwitch || gInAutoLightCmd || MGlobal::mayaState() != MGlobal::kInteractive) return;
    if (gAutoLitPanels.empty() && gSuspendedReaPencilPanels.empty()) return;

    // CRITICAL: NEVER call MGlobal::executeCommand() / MGlobal::executePythonCommand() synchronously
    // inside modelEditorChanged! Maya fires modelEditorChanged mid-command during `modelEditor -parent ...`
    // (e.g. hyperShadePanel.mel:9133 createShaderBallPanel), and running MEL here clobbers the active
    // MEL command's return value (replacing $gShaderBallEditor with "modelPanel4"!).
    // Use pure C++ M3dView queries here, and defer any MEL/Python cleanup to idle.
    std::unordered_set<std::string> watched = gAutoLitPanels;
    watched.insert(gSuspendedReaPencilPanels.begin(), gSuspendedReaPencilPanels.end());

    bool newlySuspended = false;
    for (const std::string& p : watched) {
        if (gAutoLitPendingPanels.find(p) != gAutoLitPendingPanels.end()) continue;
        M3dView view;
        M3dView::LightingMode lm = M3dView::kLightDefault;
        if (!M3dView::getM3dViewFromModelPanel(MString(p.c_str()), view) || !view.getLightingMode(lm)) {
            continue;
        }
        if (lm != M3dView::kLightAll) {
            if (gSuspendedReaPencilPanels.insert(p).second) {
                newlySuspended = true;
            }
        } else {
            if (gSuspendedReaPencilPanels.erase(p) > 0) {
                gPythonNeedsSetup = true;
            }
        }
    }

    if (newlySuspended && gLightsOffMode == 0) {
        gSuspendedReleasePending = true;
        scheduleCppPanelEventsFlush();
    }
}

static void onPanelDestroyed(const MString& panelName, void*) {
    const std::string p(panelName.asChar());
    gAutoLitPanels.erase(p);
    gAutoLitPendingPanels.erase(p);
    gSuspendedReaPencilPanels.erase(p);
    auto it = gPanelWatchCallbacks.find(p);
    if (it != gPanelWatchCallbacks.end()) {
        PanelWatchCallbacks cbs = it->second;
        gPanelWatchCallbacks.erase(it);
        if (cbs.overrideChanged) MMessage::removeCallback(cbs.overrideChanged);
        if (cbs.destroyed) MMessage::removeCallback(cbs.destroyed);
    }
}

static void watchPanelOverride(const std::string& panelName) {
    if (panelName.empty() || MGlobal::mayaState() != MGlobal::kInteractive) return;
    if (gPanelWatchCallbacks.find(panelName) != gPanelWatchCallbacks.end()) return;
    MString mPanel(panelName.c_str());
    PanelWatchCallbacks cbs;
    MStatus st1, st2;
    cbs.overrideChanged = MUiMessage::add3dViewRenderOverrideChangedCallback(mPanel, onPanelOverrideChanged, nullptr, &st1);
    if (!st1) cbs.overrideChanged = 0;
    cbs.destroyed = MUiMessage::add3dViewDestroyMsgCallback(mPanel, onPanelDestroyed, nullptr, &st2);
    if (!st2) cbs.destroyed = 0;
    if (cbs.overrideChanged || cbs.destroyed) {
        gPanelWatchCallbacks[panelName] = cbs;
    }
}

static void watchAllExistingModelPanels() {
    if (MGlobal::mayaState() != MGlobal::kInteractive) return;
    MStringArray panels;
    if (MGlobal::executeCommand("getPanel -type modelPanel", panels, false, false)) {
        for (unsigned i = 0; i < panels.length(); ++i) {
            if (panels[i].length() > 0) {
                watchPanelOverride(panels[i].asChar());
            }
        }
    }
}

static void flushCppPanelEvents() {
    gPanelEventsFlushScheduled = false;
    if (MGlobal::mayaState() != MGlobal::kInteractive) {
        gToolCheckPending = false;
        gPanelsRescanPending = false;
        gSuspendedReleasePending = false;
        return;
    }
    if (gPanelsRescanPending) {
        gPanelsRescanPending = false;
        watchAllExistingModelPanels();
    }
    if (gToolCheckPending) {
        gToolCheckPending = false;
        if (refreshQuadDrawState()) {
            MGlobal::executeCommandOnIdle("refresh;");
        }
    }
    if (gSuspendedReleasePending) {
        gSuspendedReleasePending = false;
        // Prune any panel that switched away from ReaPencil Preview before checking release
        std::vector<std::string> stale;
        for (const std::string& p : gSuspendedReaPencilPanels) {
            if (queryPanelOverrideName(p) != kOverrideName) {
                stale.push_back(p);
            }
        }
        for (const std::string& p : stale) {
            gAutoLitPanels.erase(p);
            gAutoLitPendingPanels.erase(p);
            gSuspendedReaPencilPanels.erase(p);
        }
        if (gLightsOffMode == 0 && !gSuspendedReaPencilPanels.empty() && !anyLitReaPencilPanel()) {
            MGlobal::executePythonCommand(
                "import reatoon.toon_viewport as _tv; _tv.release_gpu(keep_cpu_cache=True)",
                false, false
            );
        }
    }
}

static void onPanelsMayHaveChangedCallback(void*) {
    // NEVER call MGlobal::executeCommand("getPanel -type modelPanel") synchronously inside ModelPanelSetFocus!
    // Maya fires ModelPanelSetFocus synchronously while creating Hypershade's Material Viewer modelEditor
    // (hyperShadePanel.mel:9133), and executing MEL here clobbers the `modelEditor` return string with
    // "modelPanel4" / "modelPanel3", hijacking the user's main viewport into the ShaderBall viewer!
    gPanelsRescanPending = true;
    scheduleCppPanelEventsFlush();
}

static bool gLinesBeforeEffects = true;
static bool gPencilLinesDrawnThisFrame = false;
static MSelectionList gPencilLineHelpersCache;
static uint64_t gPencilLineHelpersRev = 0;
static uint64_t gPencilLineHelpersFrame = 0;

static void onScenePanelsResetCallback(void*) {
    gSuspendedReaPencilPanels.clear();
    gAutoLitPanels.clear();
    gAutoLitPendingPanels.clear();
    gPencilLineHelpersCache.clear();
    gPencilLineHelpersRev = 0;
    gPrevLinesIsoActive = false;
    gPrevLinesIsoHash = 0ull;
    gPrevLinesIsoPanel.clear();
    gPanelsRescanPending = true;
    scheduleCppPanelEventsFlush();
}

static void installPanelWatchCallbacks() {
    if (MGlobal::mayaState() != MGlobal::kInteractive) return;
    gPanelsRescanPending = true;
    scheduleCppPanelEventsFlush();
    if (gPanelDiscoveryCbIds.empty()) {
        MStatus st;
        MCallbackId id;
        id = MEventMessage::addEventCallback("SceneOpened", onScenePanelsResetCallback, nullptr, &st);
        if (st && id) gPanelDiscoveryCbIds.push_back(id);
        id = MEventMessage::addEventCallback("NewSceneOpened", onScenePanelsResetCallback, nullptr, &st);
        if (st && id) gPanelDiscoveryCbIds.push_back(id);
        id = MEventMessage::addEventCallback("ModelPanelSetFocus", onPanelsMayHaveChangedCallback, nullptr, &st);
        if (st && id) gPanelDiscoveryCbIds.push_back(id);
        id = MEventMessage::addEventCallback("modelEditorChanged", onModelEditorChangedCallback, nullptr, &st);
        if (st && id) gPanelDiscoveryCbIds.push_back(id);
    }
}

static void clearPanelWatchCallbacks() {
    for (MCallbackId id : gPanelDiscoveryCbIds) {
        if (id) MMessage::removeCallback(id);
    }
    gPanelDiscoveryCbIds.clear();
    for (auto& kv : gPanelWatchCallbacks) {
        if (kv.second.overrideChanged) MMessage::removeCallback(kv.second.overrideChanged);
        if (kv.second.destroyed) MMessage::removeCallback(kv.second.destroyed);
    }
    gPanelWatchCallbacks.clear();
    gAutoLitPanels.clear();
    gAutoLitPendingPanels.clear();
    gSuspendedReaPencilPanels.clear();
    gInAutoLightCmd = false;
    gInAutoToggleSwitch = false;
    gToolCheckPending = false;
    gPanelsRescanPending = false;
    gSuspendedReleasePending = false;
    gPanelEventsFlushScheduled = false;
}

static void quadDrawClayPreDraw(MDrawContext& context, const MRenderItemList&, MShaderInstance* shader) {
    if (!shader) return;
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

static bool ensureQuadDrawClayShader() {
    if (gQuadDrawClayShader) return true;
    auto renderer = MRenderer::theRenderer();
    auto shaderMgr = renderer ? renderer->getShaderManager() : nullptr;
    if (!shaderMgr) return false;
    if (!gShaderPath.empty()) {
        MString shaderMPath = utf8ToMString(gShaderPath);
        gQuadDrawClayShader = shaderMgr->getEffectsFileShader(
            shaderMPath, "DarkGrayClay", nullptr, 0, true, quadDrawClayPreDraw, toonPostDraw);
        if (gQuadDrawClayShader) {
            gQuadDrawClayShader->setIsTransparent(false);
            return true;
        }
    }
    // Fallback if OGSFX path is not yet set: dark charcoal stock Blinn shader
    gQuadDrawClayShader = shaderMgr->getStockShader(MShaderManager::k3dBlinnShader);
    if (gQuadDrawClayShader) {
        const float darkGray[4] = {0.14f, 0.14f, 0.14f, 1.0f};
        const float specCol[4] = {0.06f, 0.06f, 0.06f, 1.0f};
        gQuadDrawClayShader->setParameter("diffuseColor", darkGray);
        gQuadDrawClayShader->setParameter("specularColor", specCol);
        gQuadDrawClayShader->setIsTransparent(false);
        return true;
    }
    return false;
}

static bool ensureDefaultMatShader() {
    if (gDefaultMatShader) return true;
    auto renderer = MRenderer::theRenderer();
    auto shaderMgr = renderer ? renderer->getShaderManager() : nullptr;
    if (!shaderMgr) return false;
    if (!gShaderPath.empty()) {
        MString shaderMPath = utf8ToMString(gShaderPath);
        gDefaultMatShader = shaderMgr->getEffectsFileShader(
            shaderMPath, "DefaultGrayClay", nullptr, 0, true, quadDrawClayPreDraw, toonPostDraw);
        if (gDefaultMatShader) {
            gDefaultMatShader->setIsTransparent(false);
            return true;
        }
    }
    gDefaultMatShader = shaderMgr->getStockShader(MShaderManager::k3dBlinnShader);
    if (gDefaultMatShader) {
        const float gray[4] = {0.42f, 0.42f, 0.42f, 1.0f};
        const float spec[4] = {0.0f, 0.0f, 0.0f, 1.0f};
        gDefaultMatShader->setParameter("diffuseColor", gray);
        gDefaultMatShader->setParameter("specularColor", spec);
        gDefaultMatShader->setIsTransparent(false);
    }
    return gDefaultMatShader != nullptr;
}

static void buildQuadDrawObjectSets(const MString& panelDest) {
    gQuadDrawBgObjects.clear();
    gQuadDrawActiveObjects.clear();
    gOverlayNonMeshCache.clear();
    gOverlayImagePlaneCache.clear();
    gOverlayFrameSet.clear();
    gUseOverlayObjectSet = false;
    gHasOverlayImagePlanes = false;
    gOverlayCacheRev = ~0u;
    gOverlayCacheGeomGen = ~0u;
    gOverlayCacheFrame = ~0u;
    gHasQuadDrawBg = false;
    gHasQuadDrawActive = false;

    std::unordered_set<unsigned long long> liveKeys;
    MStringArray liveNames;
    if (MGlobal::executeCommand("ls -live -long", liveNames, false, false)) {
        for (unsigned i = 0; i < liveNames.length(); ++i) {
            MSelectionList tmp;
            if (!tmp.add(liveNames[i])) continue;
            MDagPath dp;
            if (!tmp.getDagPath(0, dp)) continue;
            if (dp.node().hasFn(MFn::kMesh)) {
                liveKeys.insert(dagPathKey(dp));
            } else {
                unsigned nShapes = 0;
                if (dp.numberOfShapesDirectlyBelow(nShapes)) {
                    for (unsigned s = 0; s < nShapes; ++s) {
                        MDagPath sp = dp;
                        if (sp.extendToShapeDirectlyBelow(s) && sp.node().hasFn(MFn::kMesh)) {
                            liveKeys.insert(dagPathKey(sp));
                        }
                    }
                }
            }
        }
    }

    std::unordered_set<unsigned long long> activeKeys;
    MSelectionList sel;
    MGlobal::getActiveSelectionList(sel);
    for (unsigned i = 0; i < sel.length(); ++i) {
        MDagPath dp;
        if (!sel.getDagPath(i, dp)) continue;
        if (dp.node().hasFn(MFn::kMesh)) {
            unsigned long long k = dagPathKey(dp);
            if (liveKeys.find(k) == liveKeys.end()) {
                activeKeys.insert(k);
            }
        } else {
            unsigned nShapes = 0;
            if (dp.numberOfShapesDirectlyBelow(nShapes)) {
                for (unsigned s = 0; s < nShapes; ++s) {
                    MDagPath sp = dp;
                    if (sp.extendToShapeDirectlyBelow(s) && sp.node().hasFn(MFn::kMesh)) {
                        unsigned long long k = dagPathKey(sp);
                        if (liveKeys.find(k) == liveKeys.end()) {
                            activeKeys.insert(k);
                        }
                    }
                }
            }
        }
    }

    bool hasIsoFilter = false;
    MSelectionList isoList;
    if (panelDest.length() > 0) {
        M3dView view;
        if (M3dView::getM3dViewFromModelPanel(panelDest, view) && view.viewIsFiltered()) {
            hasIsoFilter = true;
            view.filteredObjectList(isoList);
        }
    }

    MItDag it(MItDag::kDepthFirst, MFn::kMesh);
    for (; !it.isDone(); it.next()) {
        MDagPath dp;
        if (!it.getPath(dp) || !dp.isValid()) continue;
        MFnDagNode fnDag(dp);
        if (fnDag.isIntermediateObject()) continue;
        if (!isDagPathShadedVisible(dp)) continue;
        if (hasIsoFilter && !isPathInIsolateList(dp, isoList)) continue;

        unsigned long long k = dagPathKey(dp);
        if (activeKeys.find(k) != activeKeys.end()) {
            gQuadDrawActiveObjects.add(dp, MObject::kNullObj, true);
            gHasQuadDrawActive = true;
        } else {
            gQuadDrawBgObjects.add(dp, MObject::kNullObj, true);
            gHasQuadDrawBg = true;
        }
    }
}

class QuadDrawBgPass : public MSceneRender {
public:
    QuadDrawBgPass() : MSceneRender("ReaPencil_quaddraw_bg") {}
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }
    MSceneFilterOption renderFilterOverride() override { return kRenderShadedItems; }
    const MSelectionList* objectSetOverride() override { return &gQuadDrawBgObjects; }
    MUint64 getObjectTypeExclusions() override {
        return gHasQuadDrawBg
            ? (kExcludeNurbsCurves | kExcludeLocators | kExcludeJoints | kExcludeCameras | kExcludeLights)
            : kExcludeAll;
    }
    const MShaderInstance* shaderOverride() override { return gQuadDrawClayShader; }
    MClearOperation& clearOperation() override { return mClearOperation; }
};

class QuadDrawActivePass : public MSceneRender {
public:
    QuadDrawActivePass() : MSceneRender("ReaPencil_quaddraw_active") {}
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }
    MSceneFilterOption renderFilterOverride() override { return kRenderShadedItems; }
    const MSelectionList* objectSetOverride() override { return &gQuadDrawActiveObjects; }
    MUint64 getObjectTypeExclusions() override {
        return gHasQuadDrawActive
            ? (kExcludeNurbsCurves | kExcludeLocators | kExcludeJoints | kExcludeCameras | kExcludeLights)
            : kExcludeAll;
    }
    MClearOperation& clearOperation() override {
        mClearOperation.setMask(MClearOperation::kClearNone);
        return mClearOperation;
    }
};

class DefaultMaterialPass : public MSceneRender {
public:
    DefaultMaterialPass() : MSceneRender("ReaPencil_default_mat") {}
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }
    MSceneFilterOption renderFilterOverride() override { return kRenderShadedItems; }
    MUint64 getObjectTypeExclusions() override {
        return kExcludeNurbsCurves | kExcludeLocators | kExcludeJoints | kExcludeCameras | kExcludeLights;
    }
    const MShaderInstance* shaderOverride() override { return gDefaultMatShader; }
    MClearOperation& clearOperation() override { return mClearOperation; }
};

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
        bboxChanged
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
        auto tMultiStart = std::chrono::steady_clock::now();
        if (!gMultiFaceShader || !gGl.ensure()) return MS::kSuccess;
        if (context.getSelectionInfo()) return MS::kSuccess;

        unsigned int style = context.getDisplayStyle();
        bool isShaded = (style & (MFrameContext::kGouraudShaded | MFrameContext::kFlatShaded | MFrameContext::kTextured)) != 0;
        if (!isShaded) return MS::kSuccess;
        if (context.objectTypeExclusions() & MFrameContext::kExcludeMeshes) return MS::kSuccess;

        bool hasIsoFilter = gFrameIsoActive;
        MSelectionList isoList;
        if (!hasIsoFilter) {
            M3dView view;
            MString resPanel;
            bool isMp = false;
            if (resolveM3dViewForDestination(MString(), &context, view, resPanel, isMp) && view.viewIsFiltered()) {
                hasIsoFilter = true;
                view.filteredObjectList(isoList);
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
            if (gRtxActiveThisFrame) {
                bool hasAiSub = false;
                for (const auto& pb : entry.partialBuckets) {
                    if (pb.bucketIdx >= 0 && static_cast<size_t>(pb.bucketIdx) < gActiveBuckets.size() &&
                        gActiveBuckets[pb.bucketIdx]->params.toonMode != 2 &&
                        gActiveBuckets[pb.bucketIdx]->params.isTransparent == transparentPass) {
                        hasAiSub = true;
                        break;
                    }
                }
                if (!hasAiSub) continue;
            }
            if (!isDagPathShadedVisible(entry.dagPath)) continue;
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
                if (gRtxActiveThisFrame && gActiveBuckets[sub.bucketIdx]->params.toonMode == 2) continue;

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
        gFrameProf.multiPassMs += std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tMultiStart).count();
        return MS::kSuccess;
    }
};

static bool refreshPencilLineHelpersCache() {
    if (gPencilLineHelpersRev != gBucketRevision ||
        (!isPlaybackActive() && (gFrameCounter - gPencilLineHelpersFrame) >= 15u)) {
        gPencilLineHelpersCache.clear();
        MStatus itSt;
        MItDag it(MItDag::kDepthFirst, MFn::kPluginLocatorNode, &itSt);
        for (; itSt && !it.isDone(); it.next()) {
            MObject obj = it.currentItem();
            MFnDependencyNode fn(obj);
            if (fn.typeName() != "reaToonViewport") continue;
            MStatus pSt;
            MPlug enPlug = fn.findPlug("linePreviewEnabled", true, &pSt);
            if (pSt && !enPlug.asBool()) continue;
            MDagPath path;
            if (it.getPath(path) && path.isValid()) {
                gPencilLineHelpersCache.add(path, MObject::kNullObj, true);
            }
        }
        gPencilLineHelpersRev = gBucketRevision;
        gPencilLineHelpersFrame = gFrameCounter;
    }
    return gPencilLineHelpersCache.length() > 0;
}

class PencilLinesPass : public MSceneRender {
public:
    PencilLinesPass() : MSceneRender("ReaPencil_pencil_lines") {}
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }
    void preRender() override {
        if (auto fn = resolveAlphaPhase()) fn(0);
    }
    const MSelectionList* objectSetOverride() override {
        return &gPencilLineHelpersCache;
    }
    MSceneFilterOption renderFilterOverride() override { return kRenderNonShadedItems; }
    MClearOperation& clearOperation() override {
        mClearOperation.setMask(MClearOperation::kClearNone);
        return mClearOperation;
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

class ImagePlanePass : public MSceneRender {
public:
    ImagePlanePass() : MSceneRender("ReaPencil_image_planes") {}
    void preRender() override {
        gFrameProf.imgPre = std::chrono::steady_clock::now();
    }
    void postRender() override {
        gFrameProf.imgPlaneMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - gFrameProf.imgPre).count();
    }
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }
    const MSelectionList* objectSetOverride() override {
        // Restrict VP2 ImagePlanePass to ONLY the cached imagePlane nodes (+ parent cameras) so Maya VP2
        // does NOT traverse 8,500+ scene meshes every single frame (~120ms -> ~0.3ms)!
        return (gOverlayImagePlaneCache.length() > 0) ? &gOverlayImagePlaneCache : nullptr;
    }
    MSceneFilterOption renderFilterOverride() override {
        return kRenderShadedItems;
    }
    MUint64 getObjectTypeExclusions() override {
        if (gOverlayImagePlaneCache.length() == 0) return MFrameContext::kExcludeAll;
        // Keep kExcludeCameras cleared so VP2 traverses camera-attached imagePlanes;
        // kRenderShadedItems ensures camera wireframe icons are not drawn here.
        return MFrameContext::kExcludeAll & ~(MFrameContext::kExcludeImagePlane | MFrameContext::kExcludeCameras);
    }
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
        gFrameProf.ovPre = std::chrono::steady_clock::now();
        if (auto fn = resolveAlphaPhase()) {
            fn((gLinesBeforeEffects && gPencilLinesDrawnThisFrame) ? 2 : 0);
        }
    }
    void postRender() override {
        if (gLinesBeforeEffects && gPencilLinesDrawnThisFrame) {
            if (auto fn = resolveAlphaPhase()) fn(0);
        }
        gFrameProf.ovPassMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - gFrameProf.ovPre).count();
    }
    const MSelectionList* objectSetOverride() override {
        // Restrict VP2 OverlayPass to non-mesh UI objects (+ any component-selected mesh) when RTX owns rendering:
        // prevents Maya VP2 from traversing 100s of meshes and re-evaluating dirty VP2 shader swatches/ramps!
        if (!gUseOverlayObjectSet) return nullptr;
        return gOverlayUseDirectCache ? &gOverlayNonMeshCache : &gOverlayFrameSet;
    }
    MSceneFilterOption renderFilterOverride() override { return kRenderNonShadedItems; }
    MDisplayMode displayModeOverride() override {
        // Tell Maya VP2 not to evaluate/bake surface shaders or procedural ramps during OverlayPass
        // whenever RTX owns shaded rendering (including modeling tools & wireframe-on-shaded!).
        return (gUseOverlayObjectSet || gRtxActiveThisFrame) ? kWireFrame : kNoDisplayModeOverride;
    }
    MUint64 getObjectTypeExclusions() override {
        const MSelectionList& activeOv = gOverlayUseDirectCache ? gOverlayNonMeshCache : gOverlayFrameSet;
        if (gUseOverlayObjectSet && activeOv.length() == 0) {
            return MFrameContext::kExcludeAll;
        }
        if (gUseOverlayObjectSet && !gHasSelectedMeshComponents) {
            return MFrameContext::kExcludeMeshes | MFrameContext::kExcludeParticleInstancers | MFrameContext::kExcludeNParticles;
        }
        return MFrameContext::kExcludeNone;
    }
    MClearOperation& clearOperation() override {
        mClearOperation.setMask(MClearOperation::kClearNone);
        return mClearOperation;
    }
};

static void releaseRtxGlResources() {
    gGlInterop.flushPendingSignal();
    gRtxEngine.waitInteropDx12Done();
    gGlInterop.releaseGl();
    gRtxActiveColorTex = 0;
    gRtxActiveDepthTex = 0;
    gRtxActiveVolTex = 0;
    gRtxActiveVolIsInterop = false;
    gRtxLastFrameZeroCopy = false;
    gRtxFgBurst.clear();
    gRtxFgPresentingSubFrame = false;
    gRtxDlssFgActiveMult = 1u;
    gRtxPrevFramePlaying = false;
    gRtxHasPrevPlaybackTime = false;
    gRtxPlaybackRealFrames = 0u;
    gRtxGlValid = false;
    gRtxGlDisplayW = gRtxGlDisplayH = 0;
    if (gRtxGlColorTex) { glDeleteTextures(1, &gRtxGlColorTex); gRtxGlColorTex = 0; }
    if (gRtxGlDepthTex) { glDeleteTextures(1, &gRtxGlDepthTex); gRtxGlDepthTex = 0; }
    if (gRtxGlImagerLutTex) { glDeleteTextures(1, &gRtxGlImagerLutTex); gRtxGlImagerLutTex = 0; }
    if (gRtxGlVolFogTex) { glDeleteTextures(1, &gRtxGlVolFogTex); gRtxGlVolFogTex = 0; }
    if (gFullFgColorTex) { glDeleteTextures(1, &gFullFgColorTex); gFullFgColorTex = 0; }
    if (gFullFgDepthTex) { glDeleteTextures(1, &gFullFgDepthTex); gFullFgDepthTex = 0; }
    if (gFullFgResolveColorTex) { glDeleteTextures(1, &gFullFgResolveColorTex); gFullFgResolveColorTex = 0; }
    if (gFullFgResolveDepthTex) { glDeleteTextures(1, &gFullFgResolveDepthTex); gFullFgResolveDepthTex = 0; }
    if (gDofSrcColorTex) { glDeleteTextures(1, &gDofSrcColorTex); gDofSrcColorTex = 0; }
    if (gDofSrcDepthTex) { glDeleteTextures(1, &gDofSrcDepthTex); gDofSrcDepthTex = 0; }
    if (gDofCocTex) { glDeleteTextures(1, &gDofCocTex); gDofCocTex = 0; }
    if (gPostSrcColorTex) { glDeleteTextures(1, &gPostSrcColorTex); gPostSrcColorTex = 0; }
    if (gPostSrcDepthTex) { glDeleteTextures(1, &gPostSrcDepthTex); gPostSrcDepthTex = 0; }
    for (int mi = 0; mi < kPostBloomMips; ++mi) {
        if (gPostBloomTex[mi]) { glDeleteTextures(1, &gPostBloomTex[mi]); gPostBloomTex[mi] = 0; }
        gPostBloomW[mi] = gPostBloomH[mi] = 0;
    }
    if (gGl.loaded) {
        if (gRtxGlVao) { gGl.deleteVertexArrays(1, &gRtxGlVao); gRtxGlVao = 0; }
        if (gRtxGlProg) { gGl.deleteProgram(gRtxGlProg); gRtxGlProg = 0; }
        if (gRtxBgGradProg) { gGl.deleteProgram(gRtxBgGradProg); gRtxBgGradProg = 0; }
        if (gRtxGlVolFogProg) { gGl.deleteProgram(gRtxGlVolFogProg); gRtxGlVolFogProg = 0; }
        if (gRtxSelWireProg) { gGl.deleteProgram(gRtxSelWireProg); gRtxSelWireProg = 0; }
        if (gFastOvVao && gGl.deleteVertexArrays) { gGl.deleteVertexArrays(1, &gFastOvVao); gFastOvVao = 0; }
        if (gFastOvVbo && gGl.deleteBuffers) { gGl.deleteBuffers(1, &gFastOvVbo); gFastOvVbo = 0; }
        if (gFullFgProg) { gGl.deleteProgram(gFullFgProg); gFullFgProg = 0; }
        if (gFullFgCopyProg) { gGl.deleteProgram(gFullFgCopyProg); gFullFgCopyProg = 0; }
        if (gFullFgZcFbo && gGl.deleteFramebuffers) { gGl.deleteFramebuffers(1, &gFullFgZcFbo); gFullFgZcFbo = 0; }
        if (gFullFgResolveFbo && gGl.deleteFramebuffers) { gGl.deleteFramebuffers(1, &gFullFgResolveFbo); gFullFgResolveFbo = 0; }
        if (gDofCocProg) { gGl.deleteProgram(gDofCocProg); gDofCocProg = 0; }
        if (gDofGatherProg) { gGl.deleteProgram(gDofGatherProg); gDofGatherProg = 0; }
        if (gDofSrcFbo && gGl.deleteFramebuffers) { gGl.deleteFramebuffers(1, &gDofSrcFbo); gDofSrcFbo = 0; }
        if (gDofCocFbo && gGl.deleteFramebuffers) { gGl.deleteFramebuffers(1, &gDofCocFbo); gDofCocFbo = 0; }
        if (gPostPrefilterProg) { gGl.deleteProgram(gPostPrefilterProg); gPostPrefilterProg = 0; }
        if (gPostDownProg) { gGl.deleteProgram(gPostDownProg); gPostDownProg = 0; }
        if (gPostUpProg) { gGl.deleteProgram(gPostUpProg); gPostUpProg = 0; }
        if (gPostFinalProg) { gGl.deleteProgram(gPostFinalProg); gPostFinalProg = 0; }
        if (gPostSrcFbo && gGl.deleteFramebuffers) { gGl.deleteFramebuffers(1, &gPostSrcFbo); gPostSrcFbo = 0; }
        for (int mi = 0; mi < kPostBloomMips; ++mi) {
            if (gPostBloomFbo[mi] && gGl.deleteFramebuffers) { gGl.deleteFramebuffers(1, &gPostBloomFbo[mi]); gPostBloomFbo[mi] = 0; }
        }
        for (auto& kv : gRtxSelWireCache) {
            if (kv.second.ebo) gGl.deleteBuffers(1, &kv.second.ebo);
            if (kv.second.vbo) gGl.deleteBuffers(1, &kv.second.vbo);
            if (kv.second.vao) gGl.deleteVertexArrays(1, &kv.second.vao);
        }
    } else {
        gRtxGlVao = 0;
        gRtxGlProg = 0;
        gRtxBgGradProg = 0;
        gRtxGlVolFogProg = 0;
        gRtxSelWireProg = 0;
        gFastOvVao = 0;
        gFastOvVbo = 0;
        gFullFgProg = 0;
        gFullFgCopyProg = 0;
        gFullFgZcFbo = 0;
        gFullFgResolveFbo = 0;
        gDofCocProg = 0;
        gDofGatherProg = 0;
        gDofSrcFbo = 0;
        gDofCocFbo = 0;
        gPostPrefilterProg = 0;
        gPostDownProg = 0;
        gPostUpProg = 0;
        gPostFinalProg = 0;
        gPostSrcFbo = 0;
        for (int mi = 0; mi < kPostBloomMips; ++mi) gPostBloomFbo[mi] = 0;
    }
    gPostSrcW = gPostSrcH = 0;
    gPostSrcDepthFmt = 0;
    gDofSrcW = gDofSrcH = 0;
    gDofSrcDepthFmt = 0;
    gDofCocW = gDofCocH = 0;
    gFullFgColorW = gFullFgColorH = 0;
    gFullFgDepthW = gFullFgDepthH = 0;
    gFullFgZcFboColTex = gFullFgZcFboDepTex = 0;
    gFullFgZcFboColGen = gFullFgZcFboDepGen = 0;
    gFullFgResolveW = gFullFgResolveH = 0;
    gFullFgResolveDepthFmt = 0;
    gFullFgReadColor.clear();
    gFullFgReadDepth.clear();
    gRtxSelWireCache.clear();
    gRtxGlColorW = 0;
    gRtxGlColorH = 0;
    gRtxGlDepthW = 0;
    gRtxGlDepthH = 0;
    gRtxGlVolFogW = 0;
    gRtxGlVolFogH = 0;
    gRtxVolFogPtr = nullptr;
    gRtxVolFogW = 0;
    gRtxVolFogH = 0;
}

static bool ensureRtxGlPipeline() {
    if (!gGl.ensure()) return false;
    if (gRtxGlProg && gRtxGlVao) return true;

    const char* vsSrc =
        "#version 330 core\n"
        "out vec2 vUv;\n"
        "void main() {\n"
        "    vec2 p = vec2((gl_VertexID == 1) ? 3.0 : -1.0, (gl_VertexID == 2) ? 3.0 : -1.0);\n"
        "    vUv = p * 0.5 + 0.5;\n"
        "    gl_Position = vec4(p, 0.0, 1.0);\n"
        "}\n";
    const char* fsSrc =
        "#version 330 core\n"
        "in vec2 vUv;\n"
        "uniform sampler2D uColorTex;\n"
        "uniform sampler2D uDepthTex;\n"
        "uniform vec2 uDepthTexel;\n"
        "uniform vec2 uDepthJitter;\n"
        "uniform float uMixedDepth;\n"
        "uniform float uAlphaFromDepth;\n"
        "uniform float uReprojEnable;\n"
        "uniform mat4 uCurViewProj;\n"
        "uniform mat4 uCurInvViewProj;\n"
        "uniform mat4 uPrevViewProj;\n"
        "uniform mat4 uPrevInvViewProj;\n"
        "uniform sampler2D uImagerLutTex;\n"
        "uniform float uImagerEnable;\n"
        "uniform float uImagerExposure;\n"
        "uniform vec4 uImagerParams;\n"
        "out vec4 outColor;\n"
        "float fetchDepthAt(ivec2 p, ivec2 sz) {\n"
        "    return texelFetch(uDepthTex, clamp(p, ivec2(0), sz - ivec2(1)), 0).r;\n"
        "}\n"
        "float interpDepth1D(float am, float a, float b, float b2, float t) {\n"
        "    bool va = (a < 1.5);\n"
        "    bool vb = (b < 1.5);\n"
        "    float ga = (am < 1.5 && va) ? (a - am) : 0.0;\n"
        "    float gb = (b2 < 1.5 && vb) ? (b2 - b) : 0.0;\n"
        "    float maxGa = max(1.0 - a, 1e-6) * 0.08;\n"
        "    float maxGb = max(1.0 - b, 1e-6) * 0.08;\n"
        "    bool gaOk = (am < 1.5) && (abs(ga) <= maxGa);\n"
        "    bool gbOk = (b2 < 1.5) && (abs(gb) <= maxGb);\n"
        "    if (!gaOk) ga = 0.0;\n"
        "    if (!gbOk) gb = 0.0;\n"
        "    float za = a + ga * t;\n"
        "    float zb = b + gb * (t - 1.0);\n"
        "    if (va && vb) {\n"
        "        float stepD = abs(b - a);\n"
        "        float maxStep = max(1.0 - min(a, b), 1e-6) * 0.08;\n"
        "        if (stepD <= maxStep) {\n"
        "            float lin = mix(a, b, t);\n"
        "            float conc = min(za, zb);\n"
        "            if (gaOk && gbOk && (gb < ga - 1e-8) && (conc >= lin - 1e-7)) {\n"
        "                return conc;\n"
        "            }\n"
        "            return lin;\n"
        "        }\n"
        "        return (t < 0.5) ? za : zb;\n"
        "    }\n"
        "    if (va && t < 0.5) return za;\n"
        "    if (vb && t >= 0.5) return zb;\n"
        "    return 3.0;\n"
        "}\n"
        "float interpDepthRow(int y, int ixm, int ix0, int ix1, int ix2, float fx, ivec2 sz) {\n"
        "    return interpDepth1D(fetchDepthAt(ivec2(ixm, y), sz), fetchDepthAt(ivec2(ix0, y), sz), fetchDepthAt(ivec2(ix1, y), sz), fetchDepthAt(ivec2(ix2, y), sz), fx);\n"
        "}\n"
        "void main() {\n"
        "    vec2 sampleUv = vUv;\n"
        "    float dC = texture(uDepthTex, vUv).r;\n"
        "    vec4 c;\n"
        "    if (uReprojEnable > 0.5) {\n"
        "        vec2 ndcCur = vUv * 2.0 - 1.0;\n"
        "        vec4 wFar = uCurInvViewProj * vec4(ndcCur, 0.999, 1.0);\n"
        "        float fw = (abs(wFar.w) > 1e-6) ? wFar.w : 1.0;\n"
        "        vec4 pFar = uPrevViewProj * vec4(wFar.xyz / fw, 1.0);\n"
        "        vec2 uvRot = (pFar.w > 1e-5) ? ((pFar.xy / pFar.w) * 0.5 + 0.5) : vUv;\n"
        "        float dRot = texture(uDepthTex, clamp(uvRot, vec2(0.001), vec2(0.999))).r;\n"
        "        float dEst = min(dC, dRot);\n"
        "        sampleUv = uvRot;\n"
        "        if (dEst < 1.5) {\n"
        "            for (int it = 0; it < 2; ++it) {\n"
        "                vec4 wTry = uCurInvViewProj * vec4(ndcCur, clamp(dEst, 0.0, 0.9999) * 2.0 - 1.0, 1.0);\n"
        "                float tw = (abs(wTry.w) > 1e-6) ? wTry.w : 1.0;\n"
        "                vec4 pPrev = uPrevViewProj * vec4(wTry.xyz / tw, 1.0);\n"
        "                if (pPrev.w <= 1e-5) break;\n"
        "                vec2 uvP = (pPrev.xy / pPrev.w) * 0.5 + 0.5;\n"
        "                sampleUv = uvP;\n"
        "                float dPrev = texture(uDepthTex, clamp(uvP, vec2(0.001), vec2(0.999))).r;\n"
        "                if (dPrev < 1.5) {\n"
        "                    vec4 wPrev = uPrevInvViewProj * vec4(clamp(uvP, vec2(0.0), vec2(1.0)) * 2.0 - 1.0, clamp(dPrev, 0.0, 0.9999) * 2.0 - 1.0, 1.0);\n"
        "                    float vwPrev = (abs(wPrev.w) > 1e-6) ? wPrev.w : 1.0;\n"
        "                    vec4 cReproj = uCurViewProj * vec4(wPrev.xyz / vwPrev, 1.0);\n"
        "                    if (cReproj.w > 1e-5) {\n"
        "                        float dNew = clamp((cReproj.z / cReproj.w) * 0.5 + 0.5, 0.0, 1.0);\n"
        "                        dEst = mix(dEst, dNew, 0.75);\n"
        "                    }\n"
        "                }\n"
        "            }\n"
        "        }\n"
        "        vec2 uvFinal = clamp(sampleUv, vec2(0.001), vec2(0.999));\n"
        "        sampleUv = uvFinal;\n"
        "        c = texture(uColorTex, uvFinal);\n"
        "        float dFinal = texture(uDepthTex, uvFinal).r;\n"
        "        if (dFinal < 1.5) {\n"
        "            vec4 wF = uPrevInvViewProj * vec4(uvFinal * 2.0 - 1.0, clamp(dFinal, 0.0, 0.9999) * 2.0 - 1.0, 1.0);\n"
        "            float wf = (abs(wF.w) > 1e-6) ? wF.w : 1.0;\n"
        "            vec4 cF = uCurViewProj * vec4(wF.xyz / wf, 1.0);\n"
        "            dC = (cF.w > 1e-5) ? clamp((cF.z / cF.w) * 0.5 + 0.5, 0.0, 1.0) : dFinal;\n"
        "        } else if (dFinal < 2.5) {\n"
        "            dC = 2.0;\n"
        "        } else {\n"
        "            dC = 3.0;\n"
        "        }\n"
        "    } else {\n"
        "        c = texture(uColorTex, vUv);\n"
        "    }\n"
        "    if (uAlphaFromDepth < -0.5) {\n"
        "        if (c.a < 0.002) discard;\n"
        "    } else if (uAlphaFromDepth > 1.5) {\n"
        "        // Sky visible & RTX owns all pixels -> never discard\n"
        "    } else if (uAlphaFromDepth > 0.5) {\n"
        "        if (dC >= 2.5) discard;\n"
        "    } else {\n"
        "        if (c.a < 0.5) discard;\n"
        "    }\n"
        "    if (dC >= 1.5) {\n"
        "        gl_FragDepth = 0.999999;\n"
        "    } else {\n"
        "        vec2 dUv = clamp(sampleUv, vec2(0.0), vec2(1.0));\n"
        "        float dExact = dC;\n"
        "        if (uReprojEnable < 0.5 && uDepthTexel.x > 0.0 && uDepthTexel.y > 0.0) {\n"
        "            ivec2 dSz = textureSize(uDepthTex, 0);\n"
        "            vec2 tCoord = dUv * vec2(dSz) - (vec2(0.5) + uDepthJitter);\n"
        "            ivec2 i0 = ivec2(floor(tCoord));\n"
        "            vec2 f = clamp(tCoord - vec2(i0), vec2(0.0), vec2(1.0));\n"
        "            if (abs(f.x) > 1e-3 || abs(f.y) > 1e-3) {\n"
        "                int ixm = i0.x - 1, ix0 = i0.x, ix1 = i0.x + 1, ix2 = i0.x + 2;\n"
        "                float rm = interpDepthRow(i0.y - 1, ixm, ix0, ix1, ix2, f.x, dSz);\n"
        "                float r0 = interpDepthRow(i0.y,     ixm, ix0, ix1, ix2, f.x, dSz);\n"
        "                float r1 = interpDepthRow(i0.y + 1, ixm, ix0, ix1, ix2, f.x, dSz);\n"
        "                float r2 = interpDepthRow(i0.y + 2, ixm, ix0, ix1, ix2, f.x, dSz);\n"
        "                float rec = interpDepth1D(rm, r0, r1, r2, f.y);\n"
        "                dExact = (rec < 1.5) ? clamp(rec, 0.0, 0.999998) : 3.0;\n"
        "            }\n"
        "        }\n"
        "        if (dExact >= 1.5) {\n"
        "            gl_FragDepth = 0.999999;\n"
        "        } else {\n"
        "            float oneMinusD = max(1.0 - dExact, 1e-6);\n"
        "            float bias = (uMixedDepth > 0.5)\n"
        "                ? min(oneMinusD * 0.00015, oneMinusD * 0.0005)\n"
        "                : max(oneMinusD * 0.00005, 2.0 / 16777215.0);\n"
        "            gl_FragDepth = min(dExact + bias, 0.999998);\n"
        "        }\n"
        "    }\n"
        "    vec3 rgb = c.rgb;\n"
        "    float softA = clamp(c.a, 0.0, 1.0);\n"
        "    if (uAlphaFromDepth < -0.5 && uImagerEnable > 0.5 && softA > 1e-4) {\n"
        "        rgb /= softA;\n"
        "    }\n"
        "    if (uImagerEnable > 0.5) {\n"
        "        rgb *= uImagerExposure;\n"
        "        if (abs(uImagerParams.y - 1.0) > 1e-4) {\n"
        "            float piv = max(uImagerParams.z, 1e-4);\n"
        "            rgb = max(rgb, vec3(0.0));\n"
        "            rgb = piv * pow(rgb / piv, vec3(uImagerParams.y));\n"
        "        }\n"
        "        if (abs(uImagerParams.x - 1.0) > 1e-4) {\n"
        "            float luma = dot(rgb, vec3(0.2722287, 0.6740818, 0.0536895));\n"
        "            rgb = mix(vec3(luma), rgb, uImagerParams.x);\n"
        "        }\n"
        "        vec3 cl = clamp(rgb, vec3(0.0), vec3(1.0));\n"
        "        vec3 hdr = max(rgb - vec3(1.0), vec3(0.0));\n"
        "        float cr = texture(uImagerLutTex, vec2((cl.r * 255.0 + 0.5) / 256.0, 0.5)).r;\n"
        "        float cg = texture(uImagerLutTex, vec2((cl.g * 255.0 + 0.5) / 256.0, 0.5)).g;\n"
        "        float cb = texture(uImagerLutTex, vec2((cl.b * 255.0 + 0.5) / 256.0, 0.5)).b;\n"
        "        rgb = vec3(cr, cg, cb) + hdr;\n"
        "    }\n"
        "    if (uAlphaFromDepth < -0.5) {\n"
        "        if (uImagerEnable > 0.5) rgb *= softA;\n"
        "        outColor = vec4(rgb, softA);\n"
        "    } else {\n"
        "        outColor = vec4(rgb, 1.0);\n"
        "    }\n"
        "}\n";

    auto compile = [](GLenum type, const char* src) -> GLuint {
        GLuint s = gGl.createShader(type);
        gGl.shaderSource(s, 1, &src, nullptr);
        gGl.compileShader(s);
        GLint ok = 0;
        gGl.getShaderiv(s, GL_COMPILE_STATUS, &ok);
        if (!ok) {
            if (gGl.getShaderInfoLog) {
                char logBuf[1024] = {};
                GLsizei len = 0;
                gGl.getShaderInfoLog(s, sizeof(logBuf) - 1, &len, logBuf);
                gLastError = std::string("RTX GL shader compile error: ") + logBuf;
            }
            gGl.deleteShader(s);
            return 0;
        }
        return s;
    };
    GLuint vs = compile(GL_VERTEX_SHADER, vsSrc);
    GLuint fs = compile(GL_FRAGMENT_SHADER, fsSrc);
    if (!vs || !fs) {
        if (vs) gGl.deleteShader(vs);
        if (fs) gGl.deleteShader(fs);
        return false;
    }
    GLuint prog = gGl.createProgram();
    gGl.attachShader(prog, vs);
    gGl.attachShader(prog, fs);
    gGl.linkProgram(prog);
    gGl.deleteShader(vs);
    gGl.deleteShader(fs);
    GLint ok = 0;
    gGl.getProgramiv(prog, GL_LINK_STATUS, &ok);
    if (!ok) {
        if (gGl.getProgramInfoLog) {
            char logBuf[1024] = {};
            GLsizei len = 0;
            gGl.getProgramInfoLog(prog, sizeof(logBuf) - 1, &len, logBuf);
            gLastError = std::string("RTX GL program link error: ") + logBuf;
        }
        gGl.deleteProgram(prog);
        return false;
    }

    gRtxGlProg = prog;
    gRtxGlLocColor = gGl.getUniformLocation(prog, "uColorTex");
    gRtxGlLocDepth = gGl.getUniformLocation(prog, "uDepthTex");
    gRtxGlLocDepthTexel = gGl.getUniformLocation(prog, "uDepthTexel");
    gRtxGlLocDepthJitter = gGl.getUniformLocation(prog, "uDepthJitter");
    gRtxGlLocMixedDepth = gGl.getUniformLocation(prog, "uMixedDepth");
    gRtxGlLocAlphaFromDepth = gGl.getUniformLocation(prog, "uAlphaFromDepth");
    gRtxGlLocReprojEnable = gGl.getUniformLocation(prog, "uReprojEnable");
    gRtxGlLocCurVP = gGl.getUniformLocation(prog, "uCurViewProj");
    gRtxGlLocCurInvVP = gGl.getUniformLocation(prog, "uCurInvViewProj");
    gRtxGlLocPrevVP = gGl.getUniformLocation(prog, "uPrevViewProj");
    gRtxGlLocPrevInvVP = gGl.getUniformLocation(prog, "uPrevInvViewProj");
    gRtxGlLocImagerLut = gGl.getUniformLocation(prog, "uImagerLutTex");
    gRtxGlLocImagerEnable = gGl.getUniformLocation(prog, "uImagerEnable");
    gRtxGlLocImagerExposure = gGl.getUniformLocation(prog, "uImagerExposure");
    gRtxGlLocImagerParams = gGl.getUniformLocation(prog, "uImagerParams");
    gGl.genVertexArrays(1, &gRtxGlVao);
    return true;
}

static bool ensureFullFgGlPipeline() {
    if (!ensureRtxGlPipeline()) return false;
    if (gFullFgProg) return true;
    const char* vsSrc =
        "#version 330 core\n"
        "out vec2 vUv;\n"
        "void main() {\n"
        "    vec2 p = vec2((gl_VertexID == 1) ? 3.0 : -1.0, (gl_VertexID == 2) ? 3.0 : -1.0);\n"
        "    vUv = p * 0.5 + 0.5;\n"
        "    gl_Position = vec4(p, 0.0, 1.0);\n"
        "}\n";
    const char* fsSrc =
        "#version 330 core\n"
        "in vec2 vUv;\n"
        "uniform sampler2D uColorTex;\n"
        "uniform sampler2D uDepthTex;\n"
        "uniform float uWriteDepth;\n"
        "out vec4 outColor;\n"
        "void main() {\n"
        "    outColor = vec4(texture(uColorTex, vUv).rgb, 1.0);\n"
        "    gl_FragDepth = (uWriteDepth > 0.5) ? texture(uDepthTex, vUv).r : gl_FragCoord.z;\n"
        "}\n";
    auto compile = [](GLenum type, const char* src) -> GLuint {
        GLuint s = gGl.createShader(type);
        gGl.shaderSource(s, 1, &src, nullptr);
        gGl.compileShader(s);
        GLint ok = 0;
        gGl.getShaderiv(s, GL_COMPILE_STATUS, &ok);
        if (!ok) {
            gGl.deleteShader(s);
            return 0;
        }
        return s;
    };
    GLuint vs = compile(GL_VERTEX_SHADER, vsSrc);
    GLuint fs = compile(GL_FRAGMENT_SHADER, fsSrc);
    if (!vs || !fs) {
        if (vs) gGl.deleteShader(vs);
        if (fs) gGl.deleteShader(fs);
        return false;
    }
    GLuint prog = gGl.createProgram();
    gGl.attachShader(prog, vs);
    gGl.attachShader(prog, fs);
    gGl.linkProgram(prog);
    gGl.deleteShader(vs);
    gGl.deleteShader(fs);
    GLint linked = 0;
    gGl.getProgramiv(prog, GL_LINK_STATUS, &linked);
    if (!linked) {
        gGl.deleteProgram(prog);
        return false;
    }
    gFullFgProg = prog;
    gFullFgLocColor = gGl.getUniformLocation(prog, "uColorTex");
    gFullFgLocDepth = gGl.getUniformLocation(prog, "uDepthTex");
    gFullFgLocWriteDepth = gGl.getUniformLocation(prog, "uWriteDepth");

    // Zero-Copy GPU MRT copy shader: copies resolved viewport color + depth directly into shared DX12 <-> GL textures
    if (!gFullFgCopyProg) {
        const char* copyFsSrc =
            "#version 330 core\n"
            "in vec2 vUv;\n"
            "uniform sampler2D uSrcColor;\n"
            "uniform sampler2D uSrcDepth;\n"
            "uniform float uHasDepth;\n"
            "layout(location = 0) out vec4 outColor;\n"
            "layout(location = 1) out float outDepth;\n"
            "void main() {\n"
            "    outColor = texture(uSrcColor, vUv);\n"
            "    outDepth = (uHasDepth > 0.5) ? texture(uSrcDepth, vUv).r : 1.0;\n"
            "}\n";
        GLuint cvs = compile(GL_VERTEX_SHADER, vsSrc);
        GLuint cfs = compile(GL_FRAGMENT_SHADER, copyFsSrc);
        if (cvs && cfs) {
            GLuint cprog = gGl.createProgram();
            gGl.attachShader(cprog, cvs);
            gGl.attachShader(cprog, cfs);
            gGl.linkProgram(cprog);
            gGl.deleteShader(cvs);
            gGl.deleteShader(cfs);
            GLint clinked = 0;
            gGl.getProgramiv(cprog, GL_LINK_STATUS, &clinked);
            if (clinked) {
                gFullFgCopyProg = cprog;
                gFullFgCopyLocColor = gGl.getUniformLocation(cprog, "uSrcColor");
                gFullFgCopyLocDepth = gGl.getUniformLocation(cprog, "uSrcDepth");
                gFullFgCopyLocHasDepth = gGl.getUniformLocation(cprog, "uHasDepth");
            } else {
                gGl.deleteProgram(cprog);
            }
        } else {
            if (cvs) gGl.deleteShader(cvs);
            if (cfs) gGl.deleteShader(cfs);
        }
    }
    return true;
}

static bool ensureCameraDofGlPipeline() {
    if (!ensureRtxGlPipeline()) return false;
    if (gDofCocProg && gDofGatherProg) return true;

    const char* vsSrc =
        "#version 330 core\n"
        "out vec2 vUv;\n"
        "void main() {\n"
        "    vec2 p = vec2((gl_VertexID == 1) ? 3.0 : -1.0, (gl_VertexID == 2) ? 3.0 : -1.0);\n"
        "    vUv = p * 0.5 + 0.5;\n"
        "    gl_Position = vec4(p, 0.0, 1.0);\n"
        "}\n";

    // Pass 1: Half-res signed CoC + dilated foreground (near-field) max CoC envelope
    const char* cocFsSrc =
        "#version 330 core\n"
        "in vec2 vUv;\n"
        "uniform sampler2D uDepthTex;\n"
        "uniform vec2 uProjZ;\n"
        "uniform vec4 uDofParams;\n"   // x=focusDist, y=cocScalePx, z=maxCocPx, w=aspectRatio
        "uniform vec2 uTexelSize;\n"
        "out vec4 outCoc;\n"
        "float linearDepth(float d) {\n"
        "    if (d >= 0.999999) return 1e6;\n"
        "    float denom = (d * 2.0 - 1.0) + uProjZ.x;\n"
        "    if (abs(denom) < 1e-6) return 1e6;\n"
        "    float z = uProjZ.y / denom;\n"
        "    return (z > 1e-4) ? min(z, 1e6) : 1e6;\n"
        "}\n"
        "float signedCoc(float z) {\n"
        "    float c = uDofParams.y * (1.0 / uDofParams.x - 1.0 / max(z, 1e-4));\n"
        "    return clamp(c, -uDofParams.z, uDofParams.z);\n"
        "}\n"
        "void main() {\n"
        "    float c0 = signedCoc(linearDepth(texture(uDepthTex, vUv).r));\n"
        "    float maxNear = max(-c0, 0.0);\n"
        "    float stepPx = max(uDofParams.z * 0.35, 2.0);\n"
        "    float ar = clamp(uDofParams.w, 0.25, 4.0);\n"
        "    float sx = stepPx * inversesqrt(ar);\n"
        "    float sy = stepPx / inversesqrt(ar);\n"
        "    for (int dy = -2; dy <= 2; ++dy) {\n"
        "        for (int dx = -2; dx <= 2; ++dx) {\n"
        "            if (dx == 0 && dy == 0) continue;\n"
        "            vec2 uvS = clamp(vUv + vec2(float(dx) * sx, float(dy) * sy) * uTexelSize, vec2(0.0005), vec2(0.9995));\n"
        "            float cs = signedCoc(linearDepth(texture(uDepthTex, uvS).r));\n"
        "            float nearR = max(-cs, 0.0);\n"
        "            float distPx = length(vec2(float(dx) * sx, float(dy) * sy));\n"
        "            if (nearR > distPx - stepPx) {\n"
        "                maxNear = max(maxNear, nearR);\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "    outCoc = vec4(c0, maxNear, 0.0, 1.0);\n"
        "}\n";

    // Pass 2: Full-res Physically-Based Polygonal / Circular Bokeh Gather with Foreground/Background separation
    const char* gatherFsSrc =
        "#version 330 core\n"
        "in vec2 vUv;\n"
        "uniform sampler2D uColorTex;\n"
        "uniform sampler2D uDepthTex;\n"
        "uniform sampler2D uCocTex;\n"
        "uniform vec2 uProjZ;\n"
        "uniform vec4 uDofParams;\n"   // x=focusDist, y=cocScalePx, z=maxCocPx, w=aspectRatio
        "uniform vec4 uBokehShape;\n"  // x=blades, y=rotationRad, z=curvature, w=0
        "uniform vec2 uTexelSize;\n"
        "out vec4 outColor;\n"
        "const float PI = 3.14159265359;\n"
        "const float TWO_PI = 6.28318530718;\n"
        "const float GOLDEN_ANGLE = 2.39996322973;\n"
        "float linearDepth(float d) {\n"
        "    if (d >= 0.999999) return 1e6;\n"
        "    float denom = (d * 2.0 - 1.0) + uProjZ.x;\n"
        "    if (abs(denom) < 1e-6) return 1e6;\n"
        "    float z = uProjZ.y / denom;\n"
        "    return (z > 1e-4) ? min(z, 1e6) : 1e6;\n"
        "}\n"
        "float signedCoc(float z) {\n"
        "    float c = uDofParams.y * (1.0 / uDofParams.x - 1.0 / max(z, 1e-4));\n"
        "    return clamp(c, -uDofParams.z, uDofParams.z);\n"
        "}\n"
        "float bokehPolygonRadius(float theta, float blades, float curvature) {\n"
        "    if (blades < 2.5) return 1.0;\n"
        "    float n = clamp(blades, 3.0, 40.0);\n"
        "    float sector = TWO_PI / n;\n"
        "    float a = mod(theta, sector) - sector * 0.5;\n"
        "    float rEdge = cos(sector * 0.5) / max(cos(a), 0.15);\n"
        "    float curv = clamp(curvature, -1.0, 1.0);\n"
        "    if (curv >= 0.0) return mix(rEdge, 1.0, curv);\n"
        "    return rEdge * (1.0 + curv * 0.35 * (1.0 - rEdge));\n"
        "}\n"
        "void main() {\n"
        "    vec4 centerCol = texture(uColorTex, vUv);\n"
        "    float centerCoc = signedCoc(linearDepth(texture(uDepthTex, vUv).r));\n"
        "    float nearEnv = texture(uCocTex, vUv).g;\n"
        "    float gatherR = max(abs(centerCoc), nearEnv);\n"
        "    if (gatherR < 0.75) {\n"
        "        outColor = centerCol;\n"
        "        return;\n"
        "    }\n"
        "    int numTaps = (gatherR > 20.0) ? 80 : ((gatherR > 8.0) ? 56 : 32);\n"
        "    float fTaps = float(numTaps);\n"
        "    float blades = uBokehShape.x;\n"
        "    float rotRad = uBokehShape.y;\n"
        "    float curv = uBokehShape.z;\n"
        "    float ar = clamp(uDofParams.w, 0.1, 10.0);\n"
        "    float invSqrtAr = inversesqrt(ar);\n"
        "    float sqrtAr = 1.0 / invSqrtAr;\n"
        "    float cRot = cos(rotRad);\n"
        "    float sRot = sin(rotRad);\n"
        "    // Interleaved gradient noise per-pixel phase + subtle radial dither hides spiral ringing cleanly\n"
        "    float ign = fract(52.9829189 * fract(dot(gl_FragCoord.xy, vec2(0.06711056, 0.00583715))));\n"
        "    float ign2 = fract(52.9829189 * fract(dot(gl_FragCoord.xy + vec2(17.0, 31.0), vec2(0.06711056, 0.00583715))));\n"
        "    float baseAngle = ign * TWO_PI;\n"
        "    float centerW = (centerCoc < -0.5) ? 0.0 : (1.0 / (max(centerCoc, 0.0) * 0.35 + 1.0));\n"
        "    vec4 bgCol = centerCol * centerW;\n"
        "    float bgW = centerW;\n"
        "    vec4 fgCol = vec4(0.0);\n"
        "    float fgW = 0.0;\n"
        "    float fgCovSum = 0.0;\n"
        "    if (centerCoc < -0.5) {\n"
        "        float wC = 1.0 / (abs(centerCoc) * abs(centerCoc) * 0.015 + 1.0);\n"
        "        fgCol = centerCol * wC;\n"
        "        fgW = wC;\n"
        "        fgCovSum = 1.0;\n"
        "    }\n"
        "    float centerBgRad = max(centerCoc, 0.0);\n"
        "    for (int i = 0; i < 80; ++i) {\n"
        "        if (i >= numTaps) break;\n"
        "        float fi = float(i);\n"
        "        float rUnit = sqrt((fi + 0.25 + 0.5 * ign2) / fTaps);\n"
        "        float theta = fi * GOLDEN_ANGLE + baseAngle;\n"
        "        float polyScale = bokehPolygonRadius(theta, blades, curv);\n"
        "        vec2 dLocal = vec2(cos(theta), sin(theta)) * (rUnit * polyScale);\n"
        "        vec2 dRot = vec2(dLocal.x * cRot - dLocal.y * sRot, dLocal.x * sRot + dLocal.y * cRot);\n"
        "        vec2 offsetPx = vec2(dRot.x * invSqrtAr, dRot.y * sqrtAr) * gatherR;\n"
        "        float sampleR = rUnit * gatherR;\n"
        "        vec2 uvS = clamp(vUv + offsetPx * uTexelSize, vec2(0.0005), vec2(0.9995));\n"
        "        vec4 colS = texture(uColorTex, uvS);\n"
        "        float cocS = signedCoc(linearDepth(texture(uDepthTex, uvS).r));\n"
        "        if (cocS < -0.5) {\n"
        "            float fgRad = -cocS;\n"
        "            float cov = smoothstep(sampleR - 1.35, sampleR + 1.35, fgRad);\n"
        "            if (cov > 1e-4) {\n"
        "                float wF = cov / (fgRad * fgRad * 0.015 + 1.0);\n"
        "                fgCol += colS * wF;\n"
        "                fgW += wF;\n"
        "                fgCovSum += cov;\n"
        "            }\n"
        "        } else if (centerBgRad > 0.5) {\n"
        "            // Background sample: occlude sharp foreground & prevent sharp edges leaking into blur\n"
        "            float effBg = min(cocS, centerBgRad);\n"
        "            if (cocS >= centerBgRad - 1.0) effBg = centerBgRad;\n"
        "            float cov = smoothstep(sampleR - 1.25, sampleR + 1.25, effBg);\n"
        "            if (cov > 1e-4) {\n"
        "                float wB = cov;\n"
        "                bgCol += colS * wB;\n"
        "                bgW += wB;\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "    vec4 bgRes = (bgW > 1e-5) ? (bgCol / bgW) : centerCol;\n"
        "    float fgAlpha = clamp((fgCovSum / (fTaps + 1.0)) * 1.45, 0.0, 1.0);\n"
        "    if (centerCoc < -1.5 && fgW > 1e-5) {\n"
        "        // Inside a blurry foreground object: smoothly converge to full foreground bokeh\n"
        "        fgAlpha = max(fgAlpha, smoothstep(1.5, 4.0, -centerCoc));\n"
        "    }\n"
        "    vec4 fgRes = (fgW > 1e-5) ? (fgCol / fgW) : bgRes;\n"
        "    outColor = mix(bgRes, fgRes, fgAlpha);\n"
        "}\n";

    auto compileAndLink = [&](const char* fsCode) -> GLuint {
        auto compile = [](GLenum type, const char* src) -> GLuint {
            GLuint s = gGl.createShader(type);
            gGl.shaderSource(s, 1, &src, nullptr);
            gGl.compileShader(s);
            GLint ok = 0;
            gGl.getShaderiv(s, GL_COMPILE_STATUS, &ok);
            if (!ok) {
                if (gGl.getShaderInfoLog) {
                    char logBuf[1024] = {};
                    GLsizei len = 0;
                    gGl.getShaderInfoLog(s, sizeof(logBuf) - 1, &len, logBuf);
                    gLastError = std::string("CameraDof GL shader error: ") + logBuf;
                }
                gGl.deleteShader(s);
                return 0;
            }
            return s;
        };
        GLuint vs = compile(GL_VERTEX_SHADER, vsSrc);
        GLuint fs = compile(GL_FRAGMENT_SHADER, fsCode);
        if (!vs || !fs) {
            if (vs) gGl.deleteShader(vs);
            if (fs) gGl.deleteShader(fs);
            return 0;
        }
        GLuint prog = gGl.createProgram();
        gGl.attachShader(prog, vs);
        gGl.attachShader(prog, fs);
        gGl.linkProgram(prog);
        gGl.deleteShader(vs);
        gGl.deleteShader(fs);
        GLint linked = 0;
        gGl.getProgramiv(prog, GL_LINK_STATUS, &linked);
        if (!linked) {
            gGl.deleteProgram(prog);
            return 0;
        }
        return prog;
    };

    GLuint cocP = compileAndLink(cocFsSrc);
    GLuint gathP = cocP ? compileAndLink(gatherFsSrc) : 0;
    if (!cocP || !gathP) {
        if (cocP) gGl.deleteProgram(cocP);
        if (gathP) gGl.deleteProgram(gathP);
        return false;
    }
    gDofCocProg = cocP;
    gDofCocLocDepth = gGl.getUniformLocation(cocP, "uDepthTex");
    gDofCocLocProjZ = gGl.getUniformLocation(cocP, "uProjZ");
    gDofCocLocDofParams = gGl.getUniformLocation(cocP, "uDofParams");
    gDofCocLocTexelSize = gGl.getUniformLocation(cocP, "uTexelSize");

    gDofGatherProg = gathP;
    gDofLocColor = gGl.getUniformLocation(gathP, "uColorTex");
    gDofLocDepth = gGl.getUniformLocation(gathP, "uDepthTex");
    gDofLocCoc = gGl.getUniformLocation(gathP, "uCocTex");
    gDofLocProjZ = gGl.getUniformLocation(gathP, "uProjZ");
    gDofLocDofParams = gGl.getUniformLocation(gathP, "uDofParams");
    gDofLocBokehShape = gGl.getUniformLocation(gathP, "uBokehShape");
    gDofLocTexelSize = gGl.getUniformLocation(gathP, "uTexelSize");
    return true;
}

static bool ensurePostProcessGlPipeline() {
    if (!ensureRtxGlPipeline()) return false;
    if (gPostPrefilterProg && gPostDownProg && gPostUpProg && gPostFinalProg) return true;

    const char* vsSrc =
        "#version 330 core\n"
        "out vec2 vUv;\n"
        "void main() {\n"
        "    vec2 p = vec2((gl_VertexID == 1) ? 3.0 : -1.0, (gl_VertexID == 2) ? 3.0 : -1.0);\n"
        "    vUv = p * 0.5 + 0.5;\n"
        "    gl_Position = vec4(p, 0.0, 1.0);\n"
        "}\n";

    // Bloom Mip 0: Karis-averaged 5-tap prefilter with smooth soft-knee HDR bright pass
    const char* preFsSrc =
        "#version 330 core\n"
        "in vec2 vUv;\n"
        "uniform sampler2D uSrcTex;\n"
        "uniform vec2 uTexelSize;\n"
        "uniform vec4 uThreshParams;\n" // x=threshold, y=knee, z=fireflyClamp, w=0
        "out vec4 outColor;\n"
        "vec3 softThreshold(vec3 c, float thresh, float knee) {\n"
        "    c = clamp(c, vec3(0.0), vec3(uThreshParams.z));\n"
        "    float br = max(c.r, max(c.g, c.b));\n"
        "    float soft = clamp(br - thresh + knee, 0.0, 2.0 * knee);\n"
        "    soft = (soft * soft) / (4.0 * knee + 1e-5);\n"
        "    float contrib = max(soft, br - thresh) / max(br, 1e-5);\n"
        "    return c * max(contrib, 0.0);\n"
        "}\n"
        "float karisW(vec3 c) {\n"
        "    float l = dot(c, vec3(0.2126, 0.7152, 0.0722));\n"
        "    return 1.0 / (1.0 + max(l, 0.0));\n"
        "}\n"
        "void main() {\n"
        "    vec2 t = uTexelSize;\n"
        "    float th = uThreshParams.x;\n"
        "    float kn = max(uThreshParams.y, 1e-4);\n"
        "    vec3 c0 = softThreshold(texture(uSrcTex, vUv).rgb, th, kn);\n"
        "    vec3 c1 = softThreshold(texture(uSrcTex, vUv + vec2(-t.x, -t.y)).rgb, th, kn);\n"
        "    vec3 c2 = softThreshold(texture(uSrcTex, vUv + vec2( t.x, -t.y)).rgb, th, kn);\n"
        "    vec3 c3 = softThreshold(texture(uSrcTex, vUv + vec2(-t.x,  t.y)).rgb, th, kn);\n"
        "    vec3 c4 = softThreshold(texture(uSrcTex, vUv + vec2( t.x,  t.y)).rgb, th, kn);\n"
        "    float w0 = karisW(c0) * 0.5;\n"
        "    float w1 = karisW(c1) * 0.125;\n"
        "    float w2 = karisW(c2) * 0.125;\n"
        "    float w3 = karisW(c3) * 0.125;\n"
        "    float w4 = karisW(c4) * 0.125;\n"
        "    vec3 res = (c0 * w0 + c1 * w1 + c2 * w2 + c3 * w3 + c4 * w4) / max(w0 + w1 + w2 + w3 + w4, 1e-5);\n"
        "    outColor = vec4(res, 1.0);\n"
        "}\n";

    // Bloom Mips 1..4: Jimenez 13-tap progressive downsample (zero firefly shimmer / zero pixelation)
    const char* downFsSrc =
        "#version 330 core\n"
        "in vec2 vUv;\n"
        "uniform sampler2D uSrcTex;\n"
        "uniform vec2 uTexelSize;\n"
        "out vec4 outColor;\n"
        "void main() {\n"
        "    float x = uTexelSize.x;\n"
        "    float y = uTexelSize.y;\n"
        "    vec3 a = texture(uSrcTex, vUv + vec2(-2.0*x,  2.0*y)).rgb;\n"
        "    vec3 b = texture(uSrcTex, vUv + vec2( 0.0,    2.0*y)).rgb;\n"
        "    vec3 c = texture(uSrcTex, vUv + vec2( 2.0*x,  2.0*y)).rgb;\n"
        "    vec3 d = texture(uSrcTex, vUv + vec2(-2.0*x,  0.0  )).rgb;\n"
        "    vec3 e = texture(uSrcTex, vUv).rgb;\n"
        "    vec3 f = texture(uSrcTex, vUv + vec2( 2.0*x,  0.0  )).rgb;\n"
        "    vec3 g = texture(uSrcTex, vUv + vec2(-2.0*x, -2.0*y)).rgb;\n"
        "    vec3 h = texture(uSrcTex, vUv + vec2( 0.0,   -2.0*y)).rgb;\n"
        "    vec3 i = texture(uSrcTex, vUv + vec2( 2.0*x, -2.0*y)).rgb;\n"
        "    vec3 j = texture(uSrcTex, vUv + vec2(-x,  y)).rgb;\n"
        "    vec3 k = texture(uSrcTex, vUv + vec2( x,  y)).rgb;\n"
        "    vec3 l = texture(uSrcTex, vUv + vec2(-x, -y)).rgb;\n"
        "    vec3 m = texture(uSrcTex, vUv + vec2( x, -y)).rgb;\n"
        "    vec3 col = e * 0.125;\n"
        "    col += (a + c + g + i) * 0.03125;\n"
        "    col += (b + d + f + h) * 0.0625;\n"
        "    col += (j + k + l + m) * 0.125;\n"
        "    outColor = vec4(max(col, vec3(0.0)), 1.0);\n"
        "}\n";

    // Bloom Upsample: 9-tap tent filter (accumulated additively with GL_ONE, GL_ONE)
    const char* upFsSrc =
        "#version 330 core\n"
        "in vec2 vUv;\n"
        "uniform sampler2D uSrcTex;\n"
        "uniform vec2 uTexelSize;\n"
        "uniform float uRadius;\n"
        "out vec4 outColor;\n"
        "void main() {\n"
        "    float x = uTexelSize.x * uRadius;\n"
        "    float y = uTexelSize.y * uRadius;\n"
        "    vec3 col = texture(uSrcTex, vUv).rgb * 4.0;\n"
        "    col += texture(uSrcTex, vUv + vec2(-x,  0.0)).rgb * 2.0;\n"
        "    col += texture(uSrcTex, vUv + vec2( x,  0.0)).rgb * 2.0;\n"
        "    col += texture(uSrcTex, vUv + vec2( 0.0, -y)).rgb * 2.0;\n"
        "    col += texture(uSrcTex, vUv + vec2( 0.0,  y)).rgb * 2.0;\n"
        "    col += texture(uSrcTex, vUv + vec2(-x, -y)).rgb;\n"
        "    col += texture(uSrcTex, vUv + vec2( x, -y)).rgb;\n"
        "    col += texture(uSrcTex, vUv + vec2(-x,  y)).rgb;\n"
        "    col += texture(uSrcTex, vUv + vec2( x,  y)).rgb;\n"
        "    outColor = vec4(col * (1.0 / 16.0), 1.0);\n"
        "}\n";

    // Final Unified Post-Process Composite: Chromatic Aberration -> CAS Sharpen -> Depth/Height Fog -> HDR Bloom -> Color Grading -> Tone Map -> Vignette -> Film Grain
    const char* finalFsSrc =
        "#version 330 core\n"
        "in vec2 vUv;\n"
        "uniform sampler2D uColorTex;\n"
        "uniform sampler2D uBloomTex;\n"
        "uniform sampler2D uDepthTex;\n"
        "uniform vec2 uTexelSize;\n"
        "uniform vec4 uBloomParams;\n"  // xyz=tint*intensity, w=bloomActive
        "uniform vec4 uColorParams;\n"  // x=colorActive, y=toneMapMode, z=exposureMul, w=contrast
        "uniform vec4 uSatTemp;\n"      // x=saturation, y=temperature, z=tint, w=0
        "uniform vec4 uLift;\n"         // xyz=lift
        "uniform vec4 uGamma;\n"        // xyz=gamma
        "uniform vec4 uGain;\n"         // xyz=gain
        "uniform vec4 uVigParams;\n"    // x=vigActive, y=intensity, z=smoothness, w=roundness
        "uniform vec4 uVigColor;\n"     // xyz=color
        "uniform vec4 uLensParams;\n"   // x=chromAb, y=sharpen, z=grainInt, w=grainSize
        "uniform float uTimeSeed;\n"
        "uniform vec4 uFogParams0;\n"   // x=fogActive, y=density, z=start, w=maxOpacity
        "uniform vec4 uFogParams1;\n"   // x=baseHeight, y=heightFalloff, z=0, w=0
        "uniform vec4 uFogColor;\n"     // rgb=color, a=affectBackground
        "uniform mat4 uInvViewProj;\n"
        "uniform vec4 uCamPos;\n"
        "out vec4 outColor;\n"
        "vec3 acesTonemap(vec3 x) {\n"
        "    const float a = 2.51, b = 0.03, c = 2.43, d = 0.59, e = 0.14;\n"
        "    return clamp((x * (a * x + b)) / (x * (c * x + d) + e), vec3(0.0), vec3(1.0));\n"
        "}\n"
        "vec3 agxTonemap(vec3 val) {\n"
        "    val = max(val, vec3(1e-6));\n"
        "    const mat3 agxMat = mat3(\n"
        "        0.84247906, 0.04232824, 0.04237565,\n"
        "        0.07843360, 0.87846864, 0.07843360,\n"
        "        0.07922375, 0.07916613, 0.87914297);\n"
        "    const mat3 agxInv = mat3(\n"
        "         1.19687900, -0.05289685, -0.05297163,\n"
        "        -0.09802088,  1.15190313, -0.09804345,\n"
        "        -0.09902974, -0.09896118,  1.15107367);\n"
        "    vec3 v = agxMat * val;\n"
        "    v = clamp((log2(max(v, vec3(1e-6))) - (-12.47393)) / (4.026069 - (-12.47393)), vec3(0.0), vec3(1.0));\n"
        "    vec3 v2 = v * v, v4 = v2 * v2;\n"
        "    vec3 x = 15.5 * v4 * v2 - 40.14 * v4 * v + 31.96 * v4 - 6.868 * v2 * v + 0.4298 * v2 + 0.1191 * v - 0.00232;\n"
        "    return pow(clamp(agxInv * x, vec3(0.0), vec3(1.0)), vec3(2.2));\n"
        "}\n"
        "vec3 hableCurve(vec3 x) {\n"
        "    const float A = 0.15, B = 0.50, C = 0.10, D = 0.20, E = 0.02, F = 0.30;\n"
        "    return ((x * (A * x + C * B) + D * E) / (x * (A * x + B) + D * F)) - E / F;\n"
        "}\n"
        "vec3 filmicTonemap(vec3 x) {\n"
        "    vec3 curr = hableCurve(max(x * 2.0, vec3(0.0)));\n"
        "    vec3 wScale = vec3(1.0) / hableCurve(vec3(11.2));\n"
        "    return clamp(curr * wScale, vec3(0.0), vec3(1.0));\n"
        "}\n"
        "void main() {\n"
        "    vec4 baseSample = texture(uColorTex, vUv);\n"
        "    vec3 rgb = baseSample.rgb;\n"
        "    float outA = baseSample.a;\n"
        "    // 1. Chromatic Aberration (radial lens dispersion)\n"
        "    if (uLensParams.x > 1e-4) {\n"
        "        vec2 d = vUv - vec2(0.5);\n"
        "        vec2 off = d * dot(d, d) * (uLensParams.x * 0.032);\n"
        "        rgb.r = texture(uColorTex, clamp(vUv + off, vec2(0.0005), vec2(0.9995))).r;\n"
        "        rgb.b = texture(uColorTex, clamp(vUv - off, vec2(0.0005), vec2(0.9995))).b;\n"
        "    }\n"
        "    // 2. AMD FidelityFX CAS-style Contrast-Adaptive Sharpen\n"
        "    if (uLensParams.y > 1e-4) {\n"
        "        vec3 n = texture(uColorTex, vUv + vec2(0.0, uTexelSize.y)).rgb;\n"
        "        vec3 s = texture(uColorTex, vUv - vec2(0.0, uTexelSize.y)).rgb;\n"
        "        vec3 e = texture(uColorTex, vUv + vec2(uTexelSize.x, 0.0)).rgb;\n"
        "        vec3 w = texture(uColorTex, vUv - vec2(uTexelSize.x, 0.0)).rgb;\n"
        "        vec3 mn = min(rgb, min(min(n, s), min(e, w)));\n"
        "        vec3 mx = max(rgb, max(max(n, s), max(e, w)));\n"
        "        vec3 amp = clamp(min(mn, 2.0 - mx) / max(mx, vec3(1e-4)), vec3(0.0), vec3(1.0));\n"
        "        amp = sqrt(amp);\n"
        "        vec3 wCas = amp * (-0.18 * uLensParams.y);\n"
        "        rgb = clamp((rgb + (n + s + e + w) * wCas) / max(vec3(1.0) + 4.0 * wCas, vec3(1e-4)), vec3(0.0), vec3(100.0));\n"
        "    }\n"
        "    // 2.5. Atmospheric Depth & Exponential Height Fog (works on aiToon, RTX, hybrid & MSAA)\n"
        "    if (uFogParams0.x > 0.5 && (uFogParams0.y > 1e-5 || uFogColor.a > 1e-4)) {\n"
        "        float rawD = texture(uDepthTex, vUv).r;\n"
        "        float maxOp = clamp(uFogParams0.w, 0.0, 1.0);\n"
        "        float fogFactor = 0.0;\n"
        "        if (rawD >= 0.99999) {\n"
        "            fogFactor = clamp(uFogColor.a, 0.0, 1.0) * maxOp;\n"
        "        } else if (uFogParams0.y > 1e-5) {\n"
        "            vec4 clipP = vec4(vUv * 2.0 - 1.0, rawD * 2.0 - 1.0, 1.0);\n"
        "            vec4 worldH = uInvViewProj * clipP;\n"
        "            if (abs(worldH.w) > 1e-6) {\n"
        "                vec3 worldP = worldH.xyz / worldH.w;\n"
        "                vec3 toP = worldP - uCamPos.xyz;\n"
        "                float dist = length(toP);\n"
        "                float dEff = max(dist - uFogParams0.z, 0.0);\n"
        "                if (dEff > 1e-4) {\n"
        "                    float hScale = 1.0;\n"
        "                    if (uFogParams1.y > 1e-4) {\n"
        "                        vec3 rayDir = toP / max(dist, 1e-5);\n"
        "                        vec3 p0 = uCamPos.xyz + rayDir * min(uFogParams0.z, dist);\n"
        "                        float k = uFogParams1.y * 0.1;\n"
        "                        float t0 = clamp(k * (p0.y - uFogParams1.x), -2.5, 40.0);\n"
        "                        float t1 = clamp(k * (worldP.y - uFogParams1.x), -2.5, 40.0);\n"
        "                        float dt = t1 - t0;\n"
        "                        if (abs(dt) < 1e-3) {\n"
        "                            hScale = exp(-0.5 * (t0 + t1));\n"
        "                        } else {\n"
        "                            hScale = (exp(-t0) - exp(-t1)) / dt;\n"
        "                        }\n"
        "                        hScale = clamp(hScale, 0.0, 12.0);\n"
        "                    }\n"
        "                    float opticalDepth = dEff * uFogParams0.y * 0.02 * hScale;\n"
        "                    fogFactor = clamp(1.0 - exp(-opticalDepth), 0.0, maxOp);\n"
        "                }\n"
        "            }\n"
        "        }\n"
        "        rgb = mix(rgb, uFogColor.rgb, fogFactor);\n"
        "        if (rawD >= 0.99999 && fogFactor > 1e-4) {\n"
        "            outA = max(outA, fogFactor);\n"
        "        }\n"
        "    }\n"
        "    // 3. Multi-Mip HDR Bloom\n"
        "    if (uBloomParams.w > 0.5) {\n"
        "        vec3 bloom = texture(uBloomTex, vUv).rgb * uBloomParams.rgb;\n"
        "        rgb += bloom;\n"
        "        float bLuma = dot(bloom, vec3(0.2126, 0.7152, 0.0722));\n"
        "        outA = max(outA, clamp(bLuma * 1.8, 0.0, 1.0));\n"
        "    }\n"
        "    // 4. Color Grading & Optional Tone Mapping\n"
        "    if (uColorParams.x > 0.5) {\n"
        "        rgb *= uColorParams.z;\n"
        "        // White balance (temperature & tint)\n"
        "        float temp = uSatTemp.y;\n"
        "        float tnt = uSatTemp.z;\n"
        "        if (abs(temp) > 1e-4 || abs(tnt) > 1e-4) {\n"
        "            vec3 wb = vec3(1.0 + temp * 0.22 + tnt * 0.08, 1.0 - tnt * 0.16, 1.0 - temp * 0.22 + tnt * 0.08);\n"
        "            rgb *= max(wb, vec3(0.2));\n"
        "        }\n"
        "        // 3-Way Lift / Gamma / Gain\n"
        "        rgb = max(rgb * uGain.rgb + uLift.rgb, vec3(0.0));\n"
        "        vec3 invGamma = vec3(1.0) / max(uGamma.rgb, vec3(0.05));\n"
        "        if (any(greaterThan(abs(invGamma - vec3(1.0)), vec3(1e-4)))) {\n"
        "            rgb = pow(max(rgb, vec3(0.0)), invGamma);\n"
        "        }\n"
        "        // Contrast around linear mid-grey (0.18)\n"
        "        if (abs(uColorParams.w - 1.0) > 1e-4) {\n"
        "            rgb = max((rgb - vec3(0.18)) * uColorParams.w + vec3(0.18), vec3(0.0));\n"
        "        }\n"
        "        // Saturation\n"
        "        if (abs(uSatTemp.x - 1.0) > 1e-4) {\n"
        "            float luma = dot(rgb, vec3(0.2126, 0.7152, 0.0722));\n"
        "            rgb = max(mix(vec3(luma), rgb, uSatTemp.x), vec3(0.0));\n"
        "        }\n"
        "        // Optional Tone Mapping (0=Off keeps Maya OCIO view transform untouched)\n"
        "        int tm = int(uColorParams.y + 0.5);\n"
        "        if (tm == 1) rgb = acesTonemap(rgb);\n"
        "        else if (tm == 2) rgb = agxTonemap(rgb);\n"
        "        else if (tm == 3) rgb = filmicTonemap(rgb);\n"
        "    }\n"
        "    // 5. Vignette\n"
        "    if (uVigParams.x > 0.5 && uVigParams.y > 1e-4) {\n"
        "        vec2 d = (vUv - vec2(0.5)) * 2.0;\n"
        "        float aspect = (uTexelSize.y > 1e-7) ? (uTexelSize.x / uTexelSize.y) : 1.0;\n"
        "        d.x /= mix(1.0, max(aspect, 0.1), 1.0 - clamp(uVigParams.w, 0.0, 1.0));\n"
        "        float dist = length(d);\n"
        "        float smoothW = max(uVigParams.z, 0.05);\n"
        "        float vig = smoothstep(1.35, max(1.35 - smoothW * 1.15, 0.05), dist);\n"
        "        float factor = mix(1.0, vig, clamp(uVigParams.y, 0.0, 1.0));\n"
        "        rgb = mix(uVigColor.rgb, rgb, factor);\n"
        "    }\n"
        "    // 6. Organic Film Grain\n"
        "    if (uLensParams.z > 1e-4) {\n"
        "        vec2 gCell = floor(gl_FragCoord.xy / max(uLensParams.w, 0.5));\n"
        "        float h = fract(sin(dot(gCell + vec2(uTimeSeed, uTimeSeed * 1.37), vec2(12.9898, 78.233))) * 43758.5453);\n"
        "        float gNoise = (h - 0.5) * 2.0;\n"
        "        float luma = dot(rgb, vec3(0.2126, 0.7152, 0.0722));\n"
        "        float weight = clamp(1.0 - luma * 0.5, 0.2, 1.0);\n"
        "        rgb = max(rgb + vec3(gNoise * uLensParams.z * 0.25 * weight), vec3(0.0));\n"
        "    }\n"
        "    outColor = vec4(rgb, outA);\n"
        "}\n";

    auto compileAndLink = [&](const char* fsCode, const char* tag) -> GLuint {
        auto compile = [&](GLenum type, const char* src) -> GLuint {
            GLuint s = gGl.createShader(type);
            gGl.shaderSource(s, 1, &src, nullptr);
            gGl.compileShader(s);
            GLint ok = 0;
            gGl.getShaderiv(s, GL_COMPILE_STATUS, &ok);
            if (!ok) {
                if (gGl.getShaderInfoLog) {
                    char logBuf[1024] = {};
                    GLsizei len = 0;
                    gGl.getShaderInfoLog(s, sizeof(logBuf) - 1, &len, logBuf);
                    gLastError = std::string("PostProcess GL ") + tag + " error: " + logBuf;
                }
                gGl.deleteShader(s);
                return 0;
            }
            return s;
        };
        GLuint vs = compile(GL_VERTEX_SHADER, vsSrc);
        GLuint fs = compile(GL_FRAGMENT_SHADER, fsCode);
        if (!vs || !fs) {
            if (vs) gGl.deleteShader(vs);
            if (fs) gGl.deleteShader(fs);
            return 0;
        }
        GLuint prog = gGl.createProgram();
        gGl.attachShader(prog, vs);
        gGl.attachShader(prog, fs);
        gGl.linkProgram(prog);
        gGl.deleteShader(vs);
        gGl.deleteShader(fs);
        GLint linked = 0;
        gGl.getProgramiv(prog, GL_LINK_STATUS, &linked);
        if (!linked) {
            gGl.deleteProgram(prog);
            return 0;
        }
        return prog;
    };

    GLuint pPre = compileAndLink(preFsSrc, "prefilter");
    GLuint pDown = pPre ? compileAndLink(downFsSrc, "down") : 0;
    GLuint pUp = pDown ? compileAndLink(upFsSrc, "up") : 0;
    GLuint pFin = pUp ? compileAndLink(finalFsSrc, "final") : 0;
    if (!pPre || !pDown || !pUp || !pFin) {
        if (pPre) gGl.deleteProgram(pPre);
        if (pDown) gGl.deleteProgram(pDown);
        if (pUp) gGl.deleteProgram(pUp);
        if (pFin) gGl.deleteProgram(pFin);
        return false;
    }

    gPostPrefilterProg = pPre;
    gPostPreLocTex = gGl.getUniformLocation(pPre, "uSrcTex");
    gPostPreLocTexel = gGl.getUniformLocation(pPre, "uTexelSize");
    gPostPreLocThresh = gGl.getUniformLocation(pPre, "uThreshParams");

    gPostDownProg = pDown;
    gPostDownLocTex = gGl.getUniformLocation(pDown, "uSrcTex");
    gPostDownLocTexel = gGl.getUniformLocation(pDown, "uTexelSize");

    gPostUpProg = pUp;
    gPostUpLocTex = gGl.getUniformLocation(pUp, "uSrcTex");
    gPostUpLocTexel = gGl.getUniformLocation(pUp, "uTexelSize");
    gPostUpLocRadius = gGl.getUniformLocation(pUp, "uRadius");

    gPostFinalProg = pFin;
    gPostFinLocColor = gGl.getUniformLocation(pFin, "uColorTex");
    gPostFinLocBloom = gGl.getUniformLocation(pFin, "uBloomTex");
    gPostFinLocDepth = gGl.getUniformLocation(pFin, "uDepthTex");
    gPostFinLocTexel = gGl.getUniformLocation(pFin, "uTexelSize");
    gPostFinLocBloomParams = gGl.getUniformLocation(pFin, "uBloomParams");
    gPostFinLocColorParams = gGl.getUniformLocation(pFin, "uColorParams");
    gPostFinLocSatTemp = gGl.getUniformLocation(pFin, "uSatTemp");
    gPostFinLocLift = gGl.getUniformLocation(pFin, "uLift");
    gPostFinLocGamma = gGl.getUniformLocation(pFin, "uGamma");
    gPostFinLocGain = gGl.getUniformLocation(pFin, "uGain");
    gPostFinLocVigParams = gGl.getUniformLocation(pFin, "uVigParams");
    gPostFinLocVigColor = gGl.getUniformLocation(pFin, "uVigColor");
    gPostFinLocLensParams = gGl.getUniformLocation(pFin, "uLensParams");
    gPostFinLocTimeSeed = gGl.getUniformLocation(pFin, "uTimeSeed");
    gPostFinLocFogParams0 = gGl.getUniformLocation(pFin, "uFogParams0");
    gPostFinLocFogParams1 = gGl.getUniformLocation(pFin, "uFogParams1");
    gPostFinLocFogColor = gGl.getUniformLocation(pFin, "uFogColor");
    gPostFinLocInvViewProj = gGl.getUniformLocation(pFin, "uInvViewProj");
    gPostFinLocCamPos = gGl.getUniformLocation(pFin, "uCamPos");
    return true;
}

static bool ensureRtxBgGradPipeline() {
    if (!ensureRtxGlPipeline()) return false;
    if (gRtxBgGradProg) return true;
    const char* vsSrc =
        "#version 330 core\n"
        "out float vY;\n"
        "void main() {\n"
        "    vec2 p = vec2((gl_VertexID == 1) ? 3.0 : -1.0, (gl_VertexID == 2) ? 3.0 : -1.0);\n"
        "    vY = p.y * 0.5 + 0.5;\n"
        "    gl_Position = vec4(p, 0.999999, 1.0);\n"
        "}\n";
    const char* fsSrc =
        "#version 330 core\n"
        "in float vY;\n"
        "uniform vec4 uTop;\n"
        "uniform vec4 uBot;\n"
        "out vec4 outColor;\n"
        "void main() {\n"
        "    outColor = mix(uBot, uTop, clamp(vY, 0.0, 1.0));\n"
        "}\n";
    auto compile = [](GLenum type, const char* src) -> GLuint {
        GLuint s = gGl.createShader(type);
        gGl.shaderSource(s, 1, &src, nullptr);
        gGl.compileShader(s);
        GLint ok = 0;
        gGl.getShaderiv(s, GL_COMPILE_STATUS, &ok);
        if (!ok) {
            if (gGl.getShaderInfoLog) {
                char logBuf[1024] = {};
                GLsizei len = 0;
                gGl.getShaderInfoLog(s, sizeof(logBuf) - 1, &len, logBuf);
                gLastError = std::string("RTX GL shader compile error: ") + logBuf;
            }
            gGl.deleteShader(s);
            return 0;
        }
        return s;
    };
    GLuint vs = compile(GL_VERTEX_SHADER, vsSrc);
    GLuint fs = compile(GL_FRAGMENT_SHADER, fsSrc);
    if (!vs || !fs) {
        if (vs) gGl.deleteShader(vs);
        if (fs) gGl.deleteShader(fs);
        return false;
    }
    GLuint prog = gGl.createProgram();
    gGl.attachShader(prog, vs);
    gGl.attachShader(prog, fs);
    gGl.linkProgram(prog);
    gGl.deleteShader(vs);
    gGl.deleteShader(fs);
    GLint ok = 0;
    gGl.getProgramiv(prog, GL_LINK_STATUS, &ok);
    if (!ok) {
        if (gGl.getProgramInfoLog) {
            char logBuf[1024] = {};
            GLsizei len = 0;
            gGl.getProgramInfoLog(prog, sizeof(logBuf) - 1, &len, logBuf);
            gLastError = std::string("RTX GL program link error: ") + logBuf;
        }
        gGl.deleteProgram(prog);
        return false;
    }
    gRtxBgGradProg = prog;
    return true;
}

static bool ensureRtxVolFogGlPipeline() {
    if (!ensureRtxGlPipeline()) return false;
    if (gRtxGlVolFogProg) return true;
    const char* vsSrc =
        "#version 330 core\n"
        "out vec2 vUv;\n"
        "void main() {\n"
        "    vec2 p = vec2((gl_VertexID == 1) ? 3.0 : -1.0, (gl_VertexID == 2) ? 3.0 : -1.0);\n"
        "    vUv = p * 0.5 + 0.5;\n"
        "    gl_Position = vec4(p, 0.0, 1.0);\n"
        "}\n";
    const char* fsSrc =
        "#version 330 core\n"
        "in vec2 vUv;\n"
        "uniform sampler2D uVolFogTex;\n"
        "out vec4 outColor;\n"
        "void main() {\n"
        "    vec4 v = texture(uVolFogTex, vUv);\n"
        "    outColor = vec4(max(v.rgb, vec3(0.0)), clamp(v.a, 0.0, 1.0));\n"
        "}\n";
    auto compile = [](GLenum type, const char* src) -> GLuint {
        GLuint s = gGl.createShader(type);
        gGl.shaderSource(s, 1, &src, nullptr);
        gGl.compileShader(s);
        GLint ok = 0;
        gGl.getShaderiv(s, GL_COMPILE_STATUS, &ok);
        if (!ok) {
            if (gGl.getShaderInfoLog) {
                char logBuf[1024] = {};
                GLsizei len = 0;
                gGl.getShaderInfoLog(s, sizeof(logBuf) - 1, &len, logBuf);
                gLastError = std::string("RTX GL shader compile error: ") + logBuf;
            }
            gGl.deleteShader(s);
            return 0;
        }
        return s;
    };
    GLuint vs = compile(GL_VERTEX_SHADER, vsSrc);
    GLuint fs = compile(GL_FRAGMENT_SHADER, fsSrc);
    if (!vs || !fs) {
        if (vs) gGl.deleteShader(vs);
        if (fs) gGl.deleteShader(fs);
        return false;
    }
    GLuint prog = gGl.createProgram();
    gGl.attachShader(prog, vs);
    gGl.attachShader(prog, fs);
    gGl.linkProgram(prog);
    gGl.deleteShader(vs);
    gGl.deleteShader(fs);
    GLint ok = 0;
    gGl.getProgramiv(prog, GL_LINK_STATUS, &ok);
    if (!ok) {
        if (gGl.getProgramInfoLog) {
            char logBuf[1024] = {};
            GLsizei len = 0;
            gGl.getProgramInfoLog(prog, sizeof(logBuf) - 1, &len, logBuf);
            gLastError = std::string("RTX GL program link error: ") + logBuf;
        }
        gGl.deleteProgram(prog);
        return false;
    }
    gRtxGlVolFogProg = prog;
    gRtxGlVolFogLocTex = gGl.getUniformLocation(prog, "uVolFogTex");
    return true;
}

static void resolveActiveVolFogParams(VolFogResolved& out) {
    out = VolFogResolved{};
    if (!gRtxEnabled || gRtxVolFogUiMode == 2) return;

    if (gRtxVolFogUiMode == 1) {
        if (gRtxVolFogDensity > 1e-6f || gRtxVolFogAtten > 1e-6f) {
            out.mode = 1u;
            out.statusCode = 3;
            out.density = std::max(gRtxVolFogDensity, 0.0f);
            out.aniso = std::clamp(gRtxVolFogAniso, -0.95f, 0.95f);
            out.atten = std::max(gRtxVolFogAtten, 0.0f);
            out.color[0] = gRtxVolFogColor[0];
            out.color[1] = gRtxVolFogColor[1];
            out.color[2] = gRtxVolFogColor[2];
            out.attenColor[0] = 1.0f; out.attenColor[1] = 1.0f; out.attenColor[2] = 1.0f;
            out.maxDist = std::max(gRtxVolFogMaxDist, 5.0f);
            out.affectCam = 1.0f;
            out.samples = std::clamp(gRtxVolFogSamples, 1u, 12u);
        }
        return;
    }

    // Mode 0 (Auto): inspect defaultArnoldRenderOptions.atmosphere (aiAtmosphereVolume or aiFog)
    if (!gArnoldOptsResolved || !gArnoldOptsHandle.isValid()) {
        gArnoldOptsHandle = MObjectHandle();
        MSelectionList arnOptSel;
        MObject arnOptObj;
        if (arnOptSel.add("defaultArnoldRenderOptions") && arnOptSel.getDependNode(0, arnOptObj)) {
            gArnoldOptsHandle = MObjectHandle(arnOptObj);
        }
        gArnoldOptsResolved = true;
    }
    if (!gArnoldOptsHandle.isValid()) return;
    MStatus aSt;
    MFnDependencyNode fnArn(gArnoldOptsHandle.object(), &aSt);
    if (!aSt) return;
    MPlug atmoPlug = fnArn.findPlug("atmosphere", true, &aSt);
    if (!aSt) return;
    MPlugArray conns;
    if (!atmoPlug.connectedTo(conns, true, false) || conns.length() == 0) return;
    MFnDependencyNode fnAtmo(conns[0].node(), &aSt);
    if (!aSt) return;
    MString atmoType = fnAtmo.typeName();

    if (atmoType == "aiAtmosphereVolume") {
        float dens = std::max(readFloatPlug(fnAtmo, "density", 0.0f), 0.0f);
        float atten = std::max(readFloatPlug(fnAtmo, "attenuation", 0.0f), 0.0f);
        float affCam = std::clamp(readFloatPlug(fnAtmo, "affectCamera", 1.0f), 0.0f, 1.0f);
        if ((dens > 1e-6f || atten > 1e-6f) && affCam > 1e-5f) {
            out.mode = 1u;
            out.statusCode = 1;
            out.density = dens;
            out.aniso = std::clamp(readFloatPlug(fnAtmo, "eccentricity", 0.0f), -0.95f, 0.95f);
            out.atten = atten;
            readColorPlug(fnAtmo, "rgbDensity", out.color[0], out.color[1], out.color[2]);
            readColorPlug(fnAtmo, "rgbAttenuation", out.attenColor[0], out.attenColor[1], out.attenColor[2]);
            out.affectCam = affCam;
            out.maxDist = std::max(gRtxVolFogMaxDist, 20.0f);
            int smp = 5;
            MStatus sSt;
            MPlug sp = fnAtmo.findPlug("samples", true, &sSt);
            if (sSt) smp = sp.asInt();
            out.samples = static_cast<uint32_t>(std::clamp(smp, 1, 12));
        }
    } else if (atmoType == "aiFog") {
        float dist = std::max(readFloatPlug(fnAtmo, "distance", 0.02f), 0.0f);
        if (dist > 1e-6f) {
            out.mode = 2u;
            out.statusCode = 2;
            out.density = dist;
            readColorPlug(fnAtmo, "color", out.color[0], out.color[1], out.color[2]);
            out.height = std::max(readFloatPlug(fnAtmo, "height", 5.0f), 0.0f);
            out.groundPt[0] = readFloatPlug(fnAtmo, "groundPointX", 0.0f);
            out.groundPt[1] = readFloatPlug(fnAtmo, "groundPointY", 0.0f);
            out.groundPt[2] = readFloatPlug(fnAtmo, "groundPointZ", 0.0f);
            float gx = readFloatPlug(fnAtmo, "groundNormalX", 0.0f);
            float gy = readFloatPlug(fnAtmo, "groundNormalY", 1.0f);
            float gz = readFloatPlug(fnAtmo, "groundNormalZ", 0.0f);
            float gl = std::sqrt(gx * gx + gy * gy + gz * gz);
            if (gl > 1e-5f) { gx /= gl; gy /= gl; gz /= gl; } else { gx = 0.0f; gy = 1.0f; gz = 0.0f; }
            out.groundN[0] = gx; out.groundN[1] = gy; out.groundN[2] = gz;
            out.maxDist = std::max(gRtxVolFogMaxDist, 20.0f);
            out.affectCam = 1.0f;
            out.samples = 1u;
        }
    }
}

class ClearBackgroundPass : public MUserRenderOperation {
public:
    float c1[4] = {0.36f, 0.36f, 0.36f, 1.0f};
    float c2[4] = {0.10f, 0.10f, 0.10f, 1.0f};
    bool gradient = false;
    ClearBackgroundPass() : MUserRenderOperation("ReaPencil_clear_bg") {}
    MStatus execute(const MDrawContext& context) override {
        auto t0 = std::chrono::steady_clock::now();
        int ox = 0, oy = 0, vw = 0, vh = 0;
        context.getViewportDimensions(ox, oy, vw, vh);
        GLint prevViewport[4] = { 0, 0, vw, vh };
        GLboolean prevScissor = glIsEnabled(GL_SCISSOR_TEST);
        GLboolean prevDepthMask = GL_TRUE;
        glGetIntegerv(GL_VIEWPORT, prevViewport);
        glGetBooleanv(GL_DEPTH_WRITEMASK, &prevDepthMask);
        if (prevScissor) glDisable(GL_SCISSOR_TEST);
        if (vw > 0 && vh > 0) glViewport(ox, oy, vw, vh);
        glDepthMask(GL_TRUE);
        glClearColor(c1[0], c1[1], c1[2], c1[3]);
        glClearDepth(1.0);
        glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT);
        if (gradient && ensureRtxBgGradPipeline()) {
            GLint prevProg = 0, prevVao = 0;
            GLboolean prevBlend = glIsEnabled(GL_BLEND);
            GLboolean prevDepth = glIsEnabled(GL_DEPTH_TEST);
            GLboolean prevCull = glIsEnabled(GL_CULL_FACE);
            glGetIntegerv(GL_CURRENT_PROGRAM, &prevProg);
            glGetIntegerv(GL_VERTEX_ARRAY_BINDING, &prevVao);
            glDisable(GL_BLEND);
            glDisable(GL_DEPTH_TEST);
            glDisable(GL_CULL_FACE);
            glDepthMask(GL_FALSE);
            gGl.useProgram(gRtxBgGradProg);
            gGl.uniform4f(gGl.getUniformLocation(gRtxBgGradProg, "uTop"), c1[0], c1[1], c1[2], c1[3]);
            gGl.uniform4f(gGl.getUniformLocation(gRtxBgGradProg, "uBot"), c2[0], c2[1], c2[2], c2[3]);
            gGl.bindVertexArray(gRtxGlVao);
            glDrawArrays(GL_TRIANGLES, 0, 3);
            gGl.bindVertexArray(static_cast<GLuint>(prevVao));
            gGl.useProgram(static_cast<GLuint>(prevProg));
            if (prevBlend) glEnable(GL_BLEND); else glDisable(GL_BLEND);
            if (prevDepth) glEnable(GL_DEPTH_TEST); else glDisable(GL_DEPTH_TEST);
            if (prevCull) glEnable(GL_CULL_FACE); else glDisable(GL_CULL_FACE);
        }
        glDepthMask(prevDepthMask);
        glViewport(prevViewport[0], prevViewport[1], prevViewport[2], prevViewport[3]);
        if (prevScissor) glEnable(GL_SCISSOR_TEST);
        gFrameProf.basePassMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
        return MS::kSuccess;
    }
};

static bool ensureRtxSelWirePipeline() {
    if (!gGl.ensure()) return false;
    if (gRtxSelWireProg) return true;

    const char* vsSrc =
        "#version 330 core\n"
        "layout(location = 0) in vec3 aPos;\n"
        "uniform mat4 uMvp;\n"
        "uniform vec2 uClipOffset;\n"
        "uniform float uDepthBias;\n"
        "void main() {\n"
        "    vec4 clip = uMvp * vec4(aPos, 1.0);\n"
        "    clip.xy += uClipOffset * clip.w;\n"
        "    clip.z -= uDepthBias * clip.w;\n"
        "    gl_Position = clip;\n"
        "}\n";
    const char* fsSrc =
        "#version 330 core\n"
        "uniform vec4 uColor;\n"
        "out vec4 outColor;\n"
        "void main() {\n"
        "    outColor = uColor;\n"
        "}\n";

    auto compile = [](GLenum type, const char* src) -> GLuint {
        GLuint s = gGl.createShader(type);
        gGl.shaderSource(s, 1, &src, nullptr);
        gGl.compileShader(s);
        GLint ok = 0;
        gGl.getShaderiv(s, GL_COMPILE_STATUS, &ok);
        if (!ok) {
            if (gGl.getShaderInfoLog) {
                char logBuf[1024] = {};
                GLsizei len = 0;
                gGl.getShaderInfoLog(s, sizeof(logBuf) - 1, &len, logBuf);
                gLastError = std::string("RTX GL shader compile error: ") + logBuf;
            }
            gGl.deleteShader(s);
            return 0;
        }
        return s;
    };
    GLuint vs = compile(GL_VERTEX_SHADER, vsSrc);
    GLuint fs = compile(GL_FRAGMENT_SHADER, fsSrc);
    if (!vs || !fs) {
        if (vs) gGl.deleteShader(vs);
        if (fs) gGl.deleteShader(fs);
        return false;
    }
    GLuint prog = gGl.createProgram();
    gGl.attachShader(prog, vs);
    gGl.attachShader(prog, fs);
    gGl.linkProgram(prog);
    gGl.deleteShader(vs);
    gGl.deleteShader(fs);
    GLint ok = 0;
    gGl.getProgramiv(prog, GL_LINK_STATUS, &ok);
    if (!ok) {
        if (gGl.getProgramInfoLog) {
            char logBuf[1024] = {};
            GLsizei len = 0;
            gGl.getProgramInfoLog(prog, sizeof(logBuf) - 1, &len, logBuf);
            gLastError = std::string("RTX GL program link error: ") + logBuf;
        }
        gGl.deleteProgram(prog);
        return false;
    }

    gRtxSelWireProg = prog;
    return true;
}

// Read Maya Viewport Smooth Mesh Preview state (1 key = 0, 2 key = 1, 3 key = 2) + smoothLevel.
// Returns 0 whenever the global Smooth Mesh option is OFF or the mesh is in 1-key cage mode (displaySmoothMesh == 0).
static inline int readMeshSmoothSig(const MObject& node) {
    if (!gRtxSmoothMeshEnabled || node.isNull()) return 0;
    MStatus st;
    MFnDependencyNode fn(node, &st);
    if (!st) return 0;
    MPlug pMode = fn.findPlug("displaySmoothMesh", true, &st);
    if (!st) return 0;
    int mode = pMode.asInt(&st);
    if (!st || mode == 0) return 0;
    int lvl = 2;
    MPlug pLvl = fn.findPlug("smoothLevel", true, &st);
    if (st) {
        int v = pLvl.asInt(&st);
        if (st) lvl = std::clamp(v, 0, 6);
    }
    int keepBorder = 1;
    MPlug pKb = fn.findPlug("keepBorder", true, &st);
    if (st) keepBorder = pKb.asBool() ? 1 : 0;
    int keepHard = 0;
    MPlug pKh = fn.findPlug("keepHardEdge", true, &st);
    if (st) keepHard = pKh.asBool() ? 1 : 0;
    return (mode & 3) | (lvl << 2) | (keepBorder << 6) | (keepHard << 7);
}

static uint64_t computeMeshUvHash(
    MFnMesh& fnMesh,
    const std::string& uvSet0,
    const std::string& uvSet1,
    MFloatArray* outU0,
    MFloatArray* outV0,
    MFloatArray* outU1,
    MFloatArray* outV1
);

// Extract smooth mesh object-space vertices/normals/UVs via Maya VP2 MGeometryExtractor
// (used for in-place dynamic smooth mesh updates without BLAS rebuild when vertex count matches).
static bool extractSmoothMeshVertsOnly(
    const MDagPath& path,
    const std::string& uvSet0,
    const std::string& uvSet1,
    bool wantUvs,
    std::vector<float>& outPos,
    std::vector<float>& outNorm,
    std::vector<float>& outUv0,
    std::vector<float>& outUv1,
    uint32_t& outVertCount,
    bool& outHasNorm,
    bool& outHasUv0,
    bool& outHasUv1
) {
    outPos.clear();
    outNorm.clear();
    outUv0.clear();
    outUv1.clear();
    outVertCount = 0u;
    outHasNorm = false;
    outHasUv0 = false;
    outHasUv1 = false;

    MGeometryRequirements req;
    MVertexBufferDescriptor posDesc("", MGeometry::kPosition, MGeometry::kFloat, 3);
    MVertexBufferDescriptor normDesc("", MGeometry::kNormal, MGeometry::kFloat, 3);
    req.addVertexRequirement(posDesc);
    req.addVertexRequirement(normDesc);

    const bool hasDualUv = !uvSet1.empty();
    MVertexBufferDescriptor uv0Desc(hasDualUv ? MString(uvSet0.c_str()) : MString(""), MGeometry::kTexture, MGeometry::kFloat, 2);
    MVertexBufferDescriptor uv1Desc(MString(uvSet1.c_str()), MGeometry::kTexture, MGeometry::kFloat, 2);
    if (!uvSet0.empty()) req.addVertexRequirement(uv0Desc);
    if (hasDualUv) req.addVertexRequirement(uv1Desc);

    MIndexBufferDescriptor idxDesc(
        MIndexBufferDescriptor::kTriangle,
        "",
        MGeometry::kTriangles,
        0,
        MObject::kNullObj,
        MGeometry::kUnsignedInt32
    );
    req.addIndexingRequirement(idxDesc);

    MStatus st;
    MGeometryExtractor extractor(req, path, MHWRender::kPolyGeom_Normal, &st);
    if (!st) return false;
    const unsigned vCount = extractor.vertexCount();
    if (vCount == 0u) return false;

    outPos.resize(static_cast<size_t>(vCount) * 3u, 0.0f);
    if (!extractor.populateVertexBuffer(outPos.data(), vCount, posDesc)) return false;

    outNorm.resize(static_cast<size_t>(vCount) * 3u, 0.0f);
    outHasNorm = static_cast<bool>(extractor.populateVertexBuffer(outNorm.data(), vCount, normDesc));

    if (wantUvs && !uvSet0.empty()) {
        outUv0.resize(static_cast<size_t>(vCount) * 2u, 0.0f);
        outHasUv0 = static_cast<bool>(extractor.populateVertexBuffer(outUv0.data(), vCount, uv0Desc));
        if (hasDualUv) {
            outUv1.resize(static_cast<size_t>(vCount) * 2u, 0.0f);
            outHasUv1 = static_cast<bool>(extractor.populateVertexBuffer(outUv1.data(), vCount, uv1Desc));
        }
    }
    outVertCount = static_cast<uint32_t>(vCount);
    return true;
}

static void readMeshDispAttrs(
    const MObject& node,
    float& outHeight,
    float& outZero,
    int& outSubdivType,
    int& outSubdivIters
) {
    outHeight = 1.0f;
    outZero = 0.0f;
    outSubdivType = 0;
    outSubdivIters = 0;
    if (node.isNull()) return;
    MStatus st;
    MFnDependencyNode fn(node, &st);
    if (!st) return;
    MPlug pH = fn.findPlug("aiDispHeight", true, &st);
    if (st) outHeight = pH.asFloat();
    MPlug pZ = fn.findPlug("aiDispZeroValue", true, &st);
    if (st) outZero = pZ.asFloat();
    MPlug pSt = fn.findPlug("aiSubdivType", true, &st);
    if (st) outSubdivType = pSt.asInt();
    MPlug pSi = fn.findPlug("aiSubdivIterations", true, &st);
    if (st) outSubdivIters = std::clamp(pSi.asInt(), 0, 6);
}

// Forward-declare mesh motion classifier so displaced static/selected meshes subdivide cleanly
static int classifyMeshMotion(const MDagPath& path);

// Applies real-time 3D geometric vertex displacement (Scalar / Object VDM / Tangent VDM / World VDM, UDIM-aware)
// with adaptive Phong curved midpoint subdivision for low-poly meshes, watertight UV/UDIM seam welding, and smooth
// displaced vertex normal recomputation! Zero overhead (<0.0001ms) for meshes without displacementShader.
static void applyGeometricDisplacementToExtractedMesh(
    const MDagPath& meshPath,
    const MMatrix& worldMat,
    bool isSmoothMesh,
    reatoon_rtx::RtxGeometryGroup& grp,
    uint32_t startVertOffset,
    size_t startOpaqueIdx,
    size_t startNonOpaqueIdx,
    RtxDynMeshBinding* outBind
) {
    const MObject meshNode = meshPath.node();
    const size_t nOpqTris = (grp.opaqueIndices.size() - startOpaqueIdx) / 3u;
    const size_t nNonTris = (grp.nonOpaqueIndices.size() - startNonOpaqueIdx) / 3u;
    const size_t totalTrisInit = nOpqTris + nNonTris;
    if (totalTrisInit == 0u || startVertOffset >= grp.vertices.size()) return;

    // Fast scan: check if ANY triangle on this mesh references a bucket with active displacement
    bool hasAnyDisp = false;
    auto checkTriMats = [&](const std::vector<uint32_t>& tm, size_t startTri, size_t count) {
        for (size_t t = 0; t < count; ++t) {
            const uint32_t bIdx = tm[startTri + t] & 0xFFFFu;
            if (bIdx < gActiveBuckets.size() && gActiveBuckets[bIdx]) {
                const auto& bp = gActiveBuckets[bIdx]->params;
                if (bp.dispTexId >= 0 && bp.dispMode > 0 && std::fabs(bp.dispScale) > 1e-7f) {
                    hasAnyDisp = true;
                    return;
                }
            }
        }
    };
    checkTriMats(grp.opaqueTriMats, startOpaqueIdx / 3u, nOpqTris);
    if (!hasAnyDisp) checkTriMats(grp.nonOpaqueTriMats, startNonOpaqueIdx / 3u, nNonTris);
    if (!hasAnyDisp) return;

    float meshDispHeight = 1.0f, meshDispZero = 0.0f;
    int subdivType = 0, subdivIters = 0;
    readMeshDispAttrs(meshNode, meshDispHeight, meshDispZero, subdivType, subdivIters);
    if (std::fabs(meshDispHeight) < 1e-7f) return;

    // 1. Adaptive 1-to-4 watertight Phong curved subdivision for low-poly displaced meshes
    // Runs on ALL static AND selected/history-only meshes (classifyMeshMotion != 2), while keeping
    // high-poly deforming Alembic/skinned meshes (e.g. 100K-tri dragon) 1:1 for <0.1ms/frame playback!
    const bool allowSubdiv = !isSmoothMesh && (!outBind || classifyMeshMotion(meshPath) != 2);
    if (allowSubdiv) {
        int wantLevels = 0;
        if (subdivType != 0 && subdivIters > 0) {
            wantLevels = std::min(subdivIters, 4);
            size_t curT = totalTrisInit << (2 * wantLevels);
            while (wantLevels < 4 && curT < 16384u && curT * 4u <= 120000u) {
                curT *= 4u;
                ++wantLevels;
            }
        } else {
            size_t curT = totalTrisInit;
            while (wantLevels < 4 && curT < 16384u && curT * 4u <= 120000u) {
                curT *= 4u;
                ++wantLevels;
            }
        }
        size_t estT = totalTrisInit;
        int effLevels = 0;
        for (int lv = 0; lv < wantLevels; ++lv) {
            if (estT * 4u > 120000u) break;
            estT *= 4u;
            ++effLevels;
        }
        const float kPhong = (subdivType == 2) ? 0.0f : 0.75f; // Smooth Phong tangent-plane curvature for spheres/organic cages
        auto subdivideBuffer = [&](std::vector<uint32_t>& idxBuf, std::vector<uint32_t>& matBuf, size_t idxStart) {
            const size_t nT = (idxBuf.size() - idxStart) / 3u;
            if (nT == 0u) return;
            const size_t matStart = idxStart / 3u;
            std::vector<uint32_t> newIdx;
            std::vector<uint32_t> newMat;
            newIdx.reserve(nT * 12u);
            newMat.reserve(nT * 4u);
            std::unordered_map<uint64_t, uint32_t> edgeMid;
            edgeMid.reserve(nT * 2u);

            auto getMid = [&](uint32_t a, uint32_t b) -> uint32_t {
                const uint32_t lo = (a < b) ? a : b;
                const uint32_t hi = (a < b) ? b : a;
                const uint64_t key = (static_cast<uint64_t>(lo) << 32u) | static_cast<uint64_t>(hi);
                auto it = edgeMid.find(key);
                if (it != edgeMid.end()) return it->second;
                const reatoon_rtx::RtxVertex va = grp.vertices[a];
                const reatoon_rtx::RtxVertex vb = grp.vertices[b];
                reatoon_rtx::RtxVertex vm;
                float mx = 0.5f * (va.pos[0] + vb.pos[0]);
                float my = 0.5f * (va.pos[1] + vb.pos[1]);
                float mz = 0.5f * (va.pos[2] + vb.pos[2]);
                float nax, nay, naz, nbx, nby, nbz;
                unpackOctNormalVp(va.octNormal, nax, nay, naz);
                unpackOctNormalVp(vb.octNormal, nbx, nby, nbz);
                if (kPhong > 0.0f) {
                    const float d0 = (mx - va.pos[0]) * nax + (my - va.pos[1]) * nay + (mz - va.pos[2]) * naz;
                    const float d1 = (mx - vb.pos[0]) * nbx + (my - vb.pos[1]) * nby + (mz - vb.pos[2]) * nbz;
                    mx -= 0.5f * kPhong * (d0 * nax + d1 * nbx);
                    my -= 0.5f * kPhong * (d0 * nay + d1 * nby);
                    mz -= 0.5f * kPhong * (d0 * naz + d1 * nbz);
                }
                vm.pos[0] = mx; vm.pos[1] = my; vm.pos[2] = mz;
                float nx = nax + nbx, ny = nay + nby, nz = naz + nbz;
                float nLen = std::sqrt(nx * nx + ny * ny + nz * nz);
                if (nLen > 1e-6f) { float inv = 1.0f / nLen; nx *= inv; ny *= inv; nz *= inv; }
                else { nx = nax; ny = nay; nz = naz; }
                vm.setNormal(nx, ny, nz);
                vm.uv[0] = 0.5f * (va.uv[0] + vb.uv[0]);
                vm.uv[1] = 0.5f * (va.uv[1] + vb.uv[1]);
                float u1a = halfToFloatScalarVp(static_cast<uint16_t>(va.uv1Half2 & 0xFFFFu));
                float v1a = halfToFloatScalarVp(static_cast<uint16_t>((va.uv1Half2 >> 16u) & 0xFFFFu));
                float u1b = halfToFloatScalarVp(static_cast<uint16_t>(vb.uv1Half2 & 0xFFFFu));
                float v1b = halfToFloatScalarVp(static_cast<uint16_t>((vb.uv1Half2 >> 16u) & 0xFFFFu));
                vm.setUv1(0.5f * (u1a + u1b), 0.5f * (v1a + v1b));
                const uint32_t newId = static_cast<uint32_t>(grp.vertices.size());
                grp.vertices.push_back(vm);
                edgeMid.emplace(key, newId);
                return newId;
            };

            for (size_t t = 0; t < nT; ++t) {
                const uint32_t i0 = idxBuf[idxStart + t * 3u + 0u];
                const uint32_t i1 = idxBuf[idxStart + t * 3u + 1u];
                const uint32_t i2 = idxBuf[idxStart + t * 3u + 2u];
                const uint32_t pm = matBuf[matStart + t];
                const uint32_t m01 = getMid(i0, i1);
                const uint32_t m12 = getMid(i1, i2);
                const uint32_t m20 = getMid(i2, i0);
                const uint32_t tris[12] = {
                    i0, m01, m20,
                    m01, i1, m12,
                    m20, m12, i2,
                    m01, m12, m20
                };
                newIdx.insert(newIdx.end(), tris, tris + 12);
                newMat.push_back(pm); newMat.push_back(pm); newMat.push_back(pm); newMat.push_back(pm);
            }
            idxBuf.resize(idxStart);
            idxBuf.insert(idxBuf.end(), newIdx.begin(), newIdx.end());
            matBuf.resize(matStart);
            matBuf.insert(matBuf.end(), newMat.begin(), newMat.end());
        };
        if (effLevels > 0) {
            for (int lv = 0; lv < effLevels; ++lv) {
                subdivideBuffer(grp.opaqueIndices, grp.opaqueTriMats, startOpaqueIdx);
                subdivideBuffer(grp.nonOpaqueIndices, grp.nonOpaqueTriMats, startNonOpaqueIdx);
            }
            if (outBind) {
                outBind->isDisplacedSubdiv = true;
                outBind->cornerVertIds.clear();
                outBind->cornerNormIds.clear();
                outBind->cornerRawNormIds.clear();
                outBind->cornerUvIds.clear();
                outBind->cornerUv1Ids.clear();
            }
        }
    }

    const uint32_t vCount = static_cast<uint32_t>(grp.vertices.size()) - startVertOffset;
    if (vCount == 0u) return;
    reatoon_rtx::RtxVertex* verts = grp.vertices.data() + startVertOffset;

    // 2. Transform vertices into object space so Arnold displacementShader.scale & aiDispHeight match object scale!
    const MMatrix invWorld = worldMat.inverse();
    const double* wm = &worldMat.matrix[0][0];
    const double* iwm = &invWorld.matrix[0][0];
    const MMatrix normalMat = invWorld.transpose();
    const double* nm = &normalMat.matrix[0][0];

    std::vector<float> locPos(static_cast<size_t>(vCount) * 3u);
    std::vector<float> locNorm(static_cast<size_t>(vCount) * 3u);
    float bMin[3] = { 1e30f, 1e30f, 1e30f };
    float bMax[3] = { -1e30f, -1e30f, -1e30f };
    for (uint32_t v = 0; v < vCount; ++v) {
        const float wx = verts[v].pos[0], wy = verts[v].pos[1], wz = verts[v].pos[2];
        const float lx = static_cast<float>(wx * iwm[0] + wy * iwm[4] + wz * iwm[8]  + iwm[12]);
        const float ly = static_cast<float>(wx * iwm[1] + wy * iwm[5] + wz * iwm[9]  + iwm[13]);
        const float lz = static_cast<float>(wx * iwm[2] + wy * iwm[6] + wz * iwm[10] + iwm[14]);
        locPos[v * 3 + 0] = lx; locPos[v * 3 + 1] = ly; locPos[v * 3 + 2] = lz;
        if (lx < bMin[0]) bMin[0] = lx; if (lx > bMax[0]) bMax[0] = lx;
        if (ly < bMin[1]) bMin[1] = ly; if (ly > bMax[1]) bMax[1] = ly;
        if (lz < bMin[2]) bMin[2] = lz; if (lz > bMax[2]) bMax[2] = lz;

        float wnx, wny, wnz;
        unpackOctNormalVp(verts[v].octNormal, wnx, wny, wnz);
        // Inverse of invWorld^T normal transform is worldMat^T:
        float lnx = static_cast<float>(wnx * wm[0] + wny * wm[1] + wnz * wm[2]);
        float lny = static_cast<float>(wnx * wm[4] + wny * wm[5] + wnz * wm[6]);
        float lnz = static_cast<float>(wnx * wm[8] + wny * wm[9] + wnz * wm[10]);
        float lnLen = std::sqrt(lnx * lnx + lny * lny + lnz * lnz);
        if (lnLen > 1e-8f) { float inv = 1.0f / lnLen; lnx *= inv; lny *= inv; lnz *= inv; }
        else { lnx = 0.0f; lny = 1.0f; lnz = 0.0f; }
        locNorm[v * 3 + 0] = lnx; locNorm[v * 3 + 1] = lny; locNorm[v * 3 + 2] = lnz;
    }

    // 3. Map each local vertex to its displacement bucket & watertight geometric seam weld group
    std::vector<int> vertBucket(vCount, -1);
    bool hasTangentVdm = false;
    auto assignBuckets = [&](const std::vector<uint32_t>& idxBuf, const std::vector<uint32_t>& matBuf, size_t idxStart) {
        const size_t nT = (idxBuf.size() - idxStart) / 3u;
        const size_t matStart = idxStart / 3u;
        for (size_t t = 0; t < nT; ++t) {
            const uint32_t bIdx = matBuf[matStart + t] & 0xFFFFu;
            if (bIdx >= gActiveBuckets.size() || !gActiveBuckets[bIdx]) continue;
            const auto& bp = gActiveBuckets[bIdx]->params;
            if (bp.dispTexId < 0 || bp.dispMode <= 0 || std::fabs(bp.dispScale) <= 1e-7f) continue;
            if (bp.dispMode == 3) hasTangentVdm = true;
            for (int c = 0; c < 3; ++c) {
                const uint32_t gi = idxBuf[idxStart + t * 3u + c];
                if (gi >= startVertOffset && (gi - startVertOffset) < vCount) {
                    vertBucket[gi - startVertOffset] = static_cast<int>(bIdx);
                }
            }
        }
    };
    assignBuckets(grp.opaqueIndices, grp.opaqueTriMats, startOpaqueIdx);
    assignBuckets(grp.nonOpaqueIndices, grp.nonOpaqueTriMats, startNonOpaqueIdx);

    std::vector<uint32_t> weldId(vCount, 0u);
    uint32_t nWelds = 0u;
    if (outBind && !outBind->isSmoothMesh && outBind->cornerVertIds.size() == vCount && outBind->numPts > 0u) {
        nWelds = outBind->numPts;
        for (uint32_t v = 0; v < vCount; ++v) {
            weldId[v] = std::min(outBind->cornerVertIds[v], nWelds - 1u);
        }
    } else {
        const float dx = bMax[0] - bMin[0], dy = bMax[1] - bMin[1], dz = bMax[2] - bMin[2];
        const float diag = std::max(std::sqrt(dx * dx + dy * dy + dz * dz), 1e-3f);
        const double qScale = 100000.0 / static_cast<double>(diag);
        struct PosKey {
            int64_t x, y, z;
            bool operator==(const PosKey& o) const { return x == o.x && y == o.y && z == o.z; }
        };
        struct PosKeyHash {
            size_t operator()(const PosKey& k) const {
                uint64_t h = static_cast<uint64_t>(k.x) * 73856093ULL
                           ^ static_cast<uint64_t>(k.y) * 19349663ULL
                           ^ static_cast<uint64_t>(k.z) * 83492791ULL;
                return static_cast<size_t>(h ^ (h >> 33));
            }
        };
        std::unordered_map<PosKey, uint32_t, PosKeyHash> posMap;
        posMap.reserve(vCount);
        for (uint32_t v = 0; v < vCount; ++v) {
            PosKey pk{
                static_cast<int64_t>(std::llround(static_cast<double>(locPos[v * 3 + 0]) * qScale)),
                static_cast<int64_t>(std::llround(static_cast<double>(locPos[v * 3 + 1]) * qScale)),
                static_cast<int64_t>(std::llround(static_cast<double>(locPos[v * 3 + 2]) * qScale))
            };
            auto it = posMap.find(pk);
            if (it == posMap.end()) {
                uint32_t id = nWelds++;
                posMap.emplace(pk, id);
                weldId[v] = id;
            } else {
                weldId[v] = it->second;
            }
        }
    }

    // Optional per-vertex object-space tangent/bitangent accumulation for Tangent-Space VDM (dispMode == 3)
    std::vector<float> vertTan, vertBitan;
    if (hasTangentVdm) {
        vertTan.assign(static_cast<size_t>(vCount) * 3u, 0.0f);
        vertBitan.assign(static_cast<size_t>(vCount) * 3u, 0.0f);
        auto accumTB = [&](const std::vector<uint32_t>& idxBuf, size_t idxStart) {
            const size_t nT = (idxBuf.size() - idxStart) / 3u;
            for (size_t t = 0; t < nT; ++t) {
                const uint32_t i0 = idxBuf[idxStart + t * 3u + 0u] - startVertOffset;
                const uint32_t i1 = idxBuf[idxStart + t * 3u + 1u] - startVertOffset;
                const uint32_t i2 = idxBuf[idxStart + t * 3u + 2u] - startVertOffset;
                if (i0 >= vCount || i1 >= vCount || i2 >= vCount) continue;
                const float e1x = locPos[i1 * 3 + 0] - locPos[i0 * 3 + 0];
                const float e1y = locPos[i1 * 3 + 1] - locPos[i0 * 3 + 1];
                const float e1z = locPos[i1 * 3 + 2] - locPos[i0 * 3 + 2];
                const float e2x = locPos[i2 * 3 + 0] - locPos[i0 * 3 + 0];
                const float e2y = locPos[i2 * 3 + 1] - locPos[i0 * 3 + 1];
                const float e2z = locPos[i2 * 3 + 2] - locPos[i0 * 3 + 2];
                const float du1 = verts[i1].uv[0] - verts[i0].uv[0], dv1 = verts[i1].uv[1] - verts[i0].uv[1];
                const float du2 = verts[i2].uv[0] - verts[i0].uv[0], dv2 = verts[i2].uv[1] - verts[i0].uv[1];
                const float det = du1 * dv2 - dv1 * du2;
                if (std::fabs(det) < 1e-8f) continue;
                const float invD = 1.0f / det;
                const float tx = (e1x * dv2 - e2x * dv1) * invD;
                const float ty = (e1y * dv2 - e2y * dv1) * invD;
                const float tz = (e1z * dv2 - e2z * dv1) * invD;
                const float bx = (e2x * du1 - e1x * du2) * invD;
                const float by = (e2y * du1 - e1y * du2) * invD;
                const float bz = (e2z * du1 - e1z * du2) * invD;
                const uint32_t tri[3] = { i0, i1, i2 };
                for (uint32_t vi : tri) {
                    vertTan[vi * 3 + 0] += tx; vertTan[vi * 3 + 1] += ty; vertTan[vi * 3 + 2] += tz;
                    vertBitan[vi * 3 + 0] += bx; vertBitan[vi * 3 + 1] += by; vertBitan[vi * 3 + 2] += bz;
                }
            }
        };
        accumTB(grp.opaqueIndices, startOpaqueIdx);
        accumTB(grp.nonOpaqueIndices, startNonOpaqueIdx);
    }

    // 4. Sample displacement map & average across each watertight weld group (zero UV/UDIM seam cracks!)
    std::vector<float> grpSumN(static_cast<size_t>(nWelds) * 3u, 0.0f);
    std::vector<float> grpSumDisp(static_cast<size_t>(nWelds) * 3u, 0.0f);
    std::vector<float> grpSumScalar(nWelds, 0.0f);
    std::vector<uint32_t> grpDispCnt(nWelds, 0u);
    std::vector<int> grpDispMode(nWelds, 0);

    for (uint32_t v = 0; v < vCount; ++v) {
        const uint32_t g = weldId[v];
        grpSumN[g * 3 + 0] += locNorm[v * 3 + 0];
        grpSumN[g * 3 + 1] += locNorm[v * 3 + 1];
        grpSumN[g * 3 + 2] += locNorm[v * 3 + 2];
    }
    for (uint32_t g = 0; g < nWelds; ++g) {
        float nx = grpSumN[g * 3 + 0], ny = grpSumN[g * 3 + 1], nz = grpSumN[g * 3 + 2];
        float len = std::sqrt(nx * nx + ny * ny + nz * nz);
        if (len > 1e-8f) { float inv = 1.0f / len; grpSumN[g * 3 + 0] = nx * inv; grpSumN[g * 3 + 1] = ny * inv; grpSumN[g * 3 + 2] = nz * inv; }
        else { grpSumN[g * 3 + 0] = 0.0f; grpSumN[g * 3 + 1] = 1.0f; grpSumN[g * 3 + 2] = 0.0f; }
    }

    int dominantMode = 0;
    for (uint32_t v = 0; v < vCount; ++v) {
        const int bIdx = vertBucket[v];
        if (bIdx < 0) continue;
        const auto& bp = gActiveBuckets[bIdx]->params;
        float rgba[4] = {};
        if (!sampleCpuTextureBilinear(bp.dispTexId, verts[v].uv[0], verts[v].uv[1], rgba)) continue;
        const float effScale = bp.dispScale * meshDispHeight;
        const uint32_t g = weldId[v];
        grpDispMode[g] = bp.dispMode;
        if (dominantMode == 0) dominantMode = bp.dispMode;
        if (bp.dispMode == 1) {
            const float h = (rgba[0] - meshDispZero) * effScale;
            grpSumScalar[g] += h;
            grpDispCnt[g] += 1u;
        } else if (bp.dispMode == 2 || bp.dispMode == 4) {
            grpSumDisp[g * 3 + 0] += (rgba[0] - meshDispZero) * effScale;
            grpSumDisp[g * 3 + 1] += (rgba[1] - meshDispZero) * effScale;
            grpSumDisp[g * 3 + 2] += (rgba[2] - meshDispZero) * effScale;
            grpDispCnt[g] += 1u;
        } else if (bp.dispMode == 3) {
            const float nx = locNorm[v * 3 + 0], ny = locNorm[v * 3 + 1], nz = locNorm[v * 3 + 2];
            float tx = vertTan[v * 3 + 0], ty = vertTan[v * 3 + 1], tz = vertTan[v * 3 + 2];
            const float ndott = nx * tx + ny * ty + nz * tz;
            tx -= nx * ndott; ty -= ny * ndott; tz -= nz * ndott;
            float tLen = std::sqrt(tx * tx + ty * ty + tz * tz);
            if (tLen > 1e-6f) {
                const float invT = 1.0f / tLen;
                tx *= invT; ty *= invT; tz *= invT;
                float cx = ny * tz - nz * ty, cy = nz * tx - nx * tz, cz = nx * ty - ny * tx;
                const float bSign = (cx * vertBitan[v * 3 + 0] + cy * vertBitan[v * 3 + 1] + cz * vertBitan[v * 3 + 2] < 0.0f) ? -1.0f : 1.0f;
                const float bx = cx * bSign, by = cy * bSign, bz = cz * bSign;
                const float vx = (rgba[0] - meshDispZero) * effScale;
                const float vy = (rgba[1] - meshDispZero) * effScale;
                const float vz = (rgba[2] - meshDispZero) * effScale;
                grpSumDisp[g * 3 + 0] += tx * vx + bx * vy + nx * vz;
                grpSumDisp[g * 3 + 1] += ty * vx + by * vy + ny * vz;
                grpSumDisp[g * 3 + 2] += tz * vx + bz * vy + nz * vz;
                grpDispCnt[g] += 1u;
            }
        }
    }

    if (outBind) {
        outBind->dispMode = dominantMode;
        outBind->dispScalar.clear();
        outBind->dispVec.clear();
        if (dominantMode == 1) outBind->dispScalar.assign(vCount, 0.0f);
        else if (dominantMode >= 2) outBind->dispVec.assign(static_cast<size_t>(vCount) * 3u, 0.0f);
    }

    // Apply watertight displacement in object space (or world space for dispMode==4)
    for (uint32_t v = 0; v < vCount; ++v) {
        const uint32_t g = weldId[v];
        const uint32_t cnt = grpDispCnt[g];
        if (cnt == 0u) continue;
        const float invC = 1.0f / static_cast<float>(cnt);
        const int dm = grpDispMode[g];
        if (dm == 1) {
            const float h = grpSumScalar[g] * invC;
            locPos[v * 3 + 0] += grpSumN[g * 3 + 0] * h;
            locPos[v * 3 + 1] += grpSumN[g * 3 + 1] * h;
            locPos[v * 3 + 2] += grpSumN[g * 3 + 2] * h;
            if (outBind && outBind->dispMode == 1) outBind->dispScalar[v] = h;
        } else if (dm == 2 || dm == 3) {
            const float dx = grpSumDisp[g * 3 + 0] * invC;
            const float dy = grpSumDisp[g * 3 + 1] * invC;
            const float dz = grpSumDisp[g * 3 + 2] * invC;
            locPos[v * 3 + 0] += dx;
            locPos[v * 3 + 1] += dy;
            locPos[v * 3 + 2] += dz;
            if (outBind && outBind->dispMode >= 2) {
                outBind->dispVec[v * 3 + 0] = dx;
                outBind->dispVec[v * 3 + 1] = dy;
                outBind->dispVec[v * 3 + 2] = dz;
            }
        } else if (dm == 4) {
            const float dwx = grpSumDisp[g * 3 + 0] * invC;
            const float dwy = grpSumDisp[g * 3 + 1] * invC;
            const float dwz = grpSumDisp[g * 3 + 2] * invC;
            // Convert world delta to object delta so normal recomputation sees true displaced shape
            locPos[v * 3 + 0] += static_cast<float>(dwx * iwm[0] + dwy * iwm[4] + dwz * iwm[8]);
            locPos[v * 3 + 1] += static_cast<float>(dwx * iwm[1] + dwy * iwm[5] + dwz * iwm[9]);
            locPos[v * 3 + 2] += static_cast<float>(dwx * iwm[2] + dwy * iwm[6] + dwz * iwm[10]);
            if (outBind && outBind->dispMode == 4) {
                outBind->dispVec[v * 3 + 0] = dwx;
                outBind->dispVec[v * 3 + 1] = dwy;
                outBind->dispVec[v * 3 + 2] = dwz;
            }
        }
    }

    // 5. Recompute smooth area-weighted displaced object-space normals (preserving sharp crease edges!)
    std::vector<float> newGrpN(static_cast<size_t>(nWelds) * 3u, 0.0f);
    auto accumFaceNormals = [&](const std::vector<uint32_t>& idxBuf, size_t idxStart) {
        const size_t nT = (idxBuf.size() - idxStart) / 3u;
        for (size_t t = 0; t < nT; ++t) {
            const uint32_t i0 = idxBuf[idxStart + t * 3u + 0u] - startVertOffset;
            const uint32_t i1 = idxBuf[idxStart + t * 3u + 1u] - startVertOffset;
            const uint32_t i2 = idxBuf[idxStart + t * 3u + 2u] - startVertOffset;
            if (i0 >= vCount || i1 >= vCount || i2 >= vCount) continue;
            const float e1x = locPos[i1 * 3 + 0] - locPos[i0 * 3 + 0];
            const float e1y = locPos[i1 * 3 + 1] - locPos[i0 * 3 + 1];
            const float e1z = locPos[i1 * 3 + 2] - locPos[i0 * 3 + 2];
            const float e2x = locPos[i2 * 3 + 0] - locPos[i0 * 3 + 0];
            const float e2y = locPos[i2 * 3 + 1] - locPos[i0 * 3 + 1];
            const float e2z = locPos[i2 * 3 + 2] - locPos[i0 * 3 + 2];
            const float fnx = e1y * e2z - e1z * e2y;
            const float fny = e1z * e2x - e1x * e2z;
            const float fnz = e1x * e2y - e1y * e2x;
            const uint32_t gs[3] = { weldId[i0], weldId[i1], weldId[i2] };
            for (uint32_t g : gs) {
                newGrpN[g * 3 + 0] += fnx;
                newGrpN[g * 3 + 1] += fny;
                newGrpN[g * 3 + 2] += fnz;
            }
        }
    };
    accumFaceNormals(grp.opaqueIndices, startOpaqueIdx);
    accumFaceNormals(grp.nonOpaqueIndices, startNonOpaqueIdx);
    for (uint32_t g = 0; g < nWelds; ++g) {
        float nx = newGrpN[g * 3 + 0], ny = newGrpN[g * 3 + 1], nz = newGrpN[g * 3 + 2];
        float len = std::sqrt(nx * nx + ny * ny + nz * nz);
        if (len > 1e-12f) { float inv = 1.0f / len; newGrpN[g * 3 + 0] = nx * inv; newGrpN[g * 3 + 1] = ny * inv; newGrpN[g * 3 + 2] = nz * inv; }
        else { newGrpN[g * 3 + 0] = grpSumN[g * 3 + 0]; newGrpN[g * 3 + 1] = grpSumN[g * 3 + 1]; newGrpN[g * 3 + 2] = grpSumN[g * 3 + 2]; }
    }

    // 6. Write back displaced world-space positions & normals
    for (uint32_t v = 0; v < vCount; ++v) {
        const float lx = locPos[v * 3 + 0], ly = locPos[v * 3 + 1], lz = locPos[v * 3 + 2];
        verts[v].pos[0] = static_cast<float>(lx * wm[0] + ly * wm[4] + lz * wm[8]  + wm[12]);
        verts[v].pos[1] = static_cast<float>(lx * wm[1] + ly * wm[5] + lz * wm[9]  + wm[13]);
        verts[v].pos[2] = static_cast<float>(lx * wm[2] + ly * wm[6] + lz * wm[10] + wm[14]);

        const uint32_t g = weldId[v];
        if (grpDispCnt[g] > 0u) {
            const float onx = locNorm[v * 3 + 0], ony = locNorm[v * 3 + 1], onz = locNorm[v * 3 + 2];
            const float align = onx * grpSumN[g * 3 + 0] + ony * grpSumN[g * 3 + 1] + onz * grpSumN[g * 3 + 2];
            const float lnx = (align > 0.5f) ? newGrpN[g * 3 + 0] : onx;
            const float lny = (align > 0.5f) ? newGrpN[g * 3 + 1] : ony;
            const float lnz = (align > 0.5f) ? newGrpN[g * 3 + 2] : onz;
            float wnx = static_cast<float>(lnx * nm[0] + lny * nm[4] + lnz * nm[8]);
            float wny = static_cast<float>(lnx * nm[1] + lny * nm[5] + lnz * nm[9]);
            float wnz = static_cast<float>(lnx * nm[2] + lny * nm[6] + lnz * nm[10]);
            float wLen = std::sqrt(wnx * wnx + wny * wny + wnz * wnz);
            if (wLen > 1e-8f) { float inv = 1.0f / wLen; wnx *= inv; wny *= inv; wnz *= inv; }
            else { wnx = 0.0f; wny = 1.0f; wnz = 0.0f; }
            verts[v].setNormal(wnx, wny, wnz);
        }
    }
}

static bool extractSmoothMeshToRtxGroup(
    const MDagPath& path,
    int smoothSig,
    int fullMatIdx,
    const std::vector<MeshMaterialLookup::FaceRangeBucket>* partialBuckets,
    const std::vector<reatoon_rtx::RtxMaterial>& materials,
    reatoon_rtx::RtxGeometryGroup& grp,
    RtxDynMeshBinding* outBind,
    const MMatrix* customWorldMat,
    uint32_t objId
) {
    MStatus st;
    MFnMesh fnMesh(path, &st);
    if (!st) return false;
    const uint32_t nCagePts = static_cast<uint32_t>(std::max(fnMesh.numVertices(&st), 0));
    const uint32_t nCagePolys = static_cast<uint32_t>(std::max(fnMesh.numPolygons(&st), 0));
    if (!st || nCagePts == 0u || nCagePolys == 0u) return false;

    // Detect primary and optional secondary UV sets (matching cage path)
    std::string usedUvSet0, usedUvSet1;
    {
        MStringArray uvSetNames;
        fnMesh.getUVSetNames(uvSetNames);
        if (uvSetNames.length() == 1u) {
            MFloatArray tmpU, tmpV;
            if (fnMesh.getUVs(tmpU, tmpV, &uvSetNames[0]) && tmpU.length() > 0) {
                usedUvSet0 = uvSetNames[0].asChar();
            }
        } else if (uvSetNames.length() > 1u) {
            for (unsigned ui = 0; ui < uvSetNames.length(); ++ui) {
                MFloatArray tmpU, tmpV;
                if (fnMesh.getUVs(tmpU, tmpV, &uvSetNames[ui]) && tmpU.length() > 0) {
                    if (usedUvSet0.empty()) usedUvSet0 = uvSetNames[ui].asChar();
                    else if (usedUvSet1.empty()) { usedUvSet1 = uvSetNames[ui].asChar(); break; }
                }
            }
        }
    }

    MGeometryRequirements req;
    MVertexBufferDescriptor posDesc("", MGeometry::kPosition, MGeometry::kFloat, 3);
    MVertexBufferDescriptor normDesc("", MGeometry::kNormal, MGeometry::kFloat, 3);
    req.addVertexRequirement(posDesc);
    req.addVertexRequirement(normDesc);

    const bool reqUv0 = !usedUvSet0.empty();
    const bool reqUv1 = !usedUvSet1.empty();
    MVertexBufferDescriptor uv0Desc(reqUv1 ? MString(usedUvSet0.c_str()) : MString(""), MGeometry::kTexture, MGeometry::kFloat, 2);
    MVertexBufferDescriptor uv1Desc(MString(usedUvSet1.c_str()), MGeometry::kTexture, MGeometry::kFloat, 2);
    if (reqUv0) req.addVertexRequirement(uv0Desc);
    if (reqUv1) req.addVertexRequirement(uv1Desc);

    std::vector<MIndexBufferDescriptor> idxDescs;
    std::vector<int> descMats;
    if (fullMatIdx >= 0) {
        if (static_cast<size_t>(fullMatIdx) >= materials.size()) return false;
        MIndexBufferDescriptor desc(
            MIndexBufferDescriptor::kTriangle,
            "",
            MGeometry::kTriangles,
            0,
            MObject::kNullObj,
            MGeometry::kUnsignedInt32
        );
        req.addIndexingRequirement(desc);
        idxDescs.push_back(desc);
        descMats.push_back(fullMatIdx);
    } else if (partialBuckets && !partialBuckets->empty()) {
        idxDescs.reserve(partialBuckets->size());
        descMats.reserve(partialBuckets->size());
        for (size_t k = 0; k < partialBuckets->size(); ++k) {
            const auto& pb = (*partialBuckets)[k];
            if (pb.comp.isNull() || pb.bucketIdx < 0 || static_cast<size_t>(pb.bucketIdx) >= materials.size()) continue;
            MString idxName = MString("rp_rtx_sm_idx_") + static_cast<int>(k);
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
            descMats.push_back(pb.bucketIdx);
        }
    }
    if (idxDescs.empty()) return false;

    MGeometryExtractor extractor(req, path, MHWRender::kPolyGeom_Normal, &st);
    if (!st) return false;
    const unsigned vCount = extractor.vertexCount();
    if (vCount == 0u) return false;

    static std::vector<float> sSmPos, sSmNorm, sSmUv0, sSmUv1;
    sSmPos.resize(static_cast<size_t>(vCount) * 3u);
    if (!extractor.populateVertexBuffer(sSmPos.data(), vCount, posDesc)) return false;

    sSmNorm.resize(static_cast<size_t>(vCount) * 3u);
    const bool hasNorm = static_cast<bool>(extractor.populateVertexBuffer(sSmNorm.data(), vCount, normDesc));

    bool hasUv0 = false;
    bool hasUv1 = false;
    if (reqUv0) {
        sSmUv0.resize(static_cast<size_t>(vCount) * 2u);
        hasUv0 = static_cast<bool>(extractor.populateVertexBuffer(sSmUv0.data(), vCount, uv0Desc));
    }
    if (reqUv1) {
        sSmUv1.resize(static_cast<size_t>(vCount) * 2u);
        hasUv1 = static_cast<bool>(extractor.populateVertexBuffer(sSmUv1.data(), vCount, uv1Desc));
    }

    MMatrix worldMat = customWorldMat ? *customWorldMat : path.inclusiveMatrix(&st);
    if (!customWorldMat && !st) worldMat.setToIdentity();
    const double* wm = &worldMat.matrix[0][0];
    const float m00 = static_cast<float>(wm[0]), m01 = static_cast<float>(wm[1]), m02 = static_cast<float>(wm[2]);
    const float m10 = static_cast<float>(wm[4]), m11 = static_cast<float>(wm[5]), m12 = static_cast<float>(wm[6]);
    const float m20 = static_cast<float>(wm[8]), m21 = static_cast<float>(wm[9]), m22 = static_cast<float>(wm[10]);
    const float tx  = static_cast<float>(wm[12]), ty = static_cast<float>(wm[13]), tz = static_cast<float>(wm[14]);
    const bool isUnitRot =
        (std::fabs(m00 - 1.0f) < 1e-6f && std::fabs(m11 - 1.0f) < 1e-6f && std::fabs(m22 - 1.0f) < 1e-6f &&
         std::fabs(m01) < 1e-6f && std::fabs(m02) < 1e-6f &&
         std::fabs(m10) < 1e-6f && std::fabs(m12) < 1e-6f &&
         std::fabs(m20) < 1e-6f && std::fabs(m21) < 1e-6f);
    const bool isIdentity = isUnitRot && (std::fabs(tx) < 1e-6f && std::fabs(ty) < 1e-6f && std::fabs(tz) < 1e-6f);

    float n00 = 1.0f, n01 = 0.0f, n02 = 0.0f;
    float n10 = 0.0f, n11 = 1.0f, n12 = 0.0f;
    float n20 = 0.0f, n21 = 0.0f, n22 = 1.0f;
    if (!isUnitRot) {
        MMatrix normalMat = worldMat.inverse().transpose();
        const double* nm = &normalMat.matrix[0][0];
        n00 = static_cast<float>(nm[0]); n01 = static_cast<float>(nm[1]); n02 = static_cast<float>(nm[2]);
        n10 = static_cast<float>(nm[4]); n11 = static_cast<float>(nm[5]); n12 = static_cast<float>(nm[6]);
        n20 = static_cast<float>(nm[8]); n21 = static_cast<float>(nm[9]); n22 = static_cast<float>(nm[10]);
    }

    const uint32_t startVertOffset = static_cast<uint32_t>(grp.vertices.size());
    const size_t startOpaqueIdx = grp.opaqueIndices.size();
    const size_t startNonOpaqueIdx = grp.nonOpaqueIndices.size();
    grp.vertices.resize(static_cast<size_t>(startVertOffset) + static_cast<size_t>(vCount));
    reatoon_rtx::RtxVertex* dstV = grp.vertices.data() + startVertOffset;
    const float* pPos = sSmPos.data();
    const float* pNorm = hasNorm ? sSmNorm.data() : nullptr;
    const float* pUv0 = hasUv0 ? sSmUv0.data() : nullptr;
    const float* pUv1 = hasUv1 ? sSmUv1.data() : nullptr;

    for (unsigned i = 0; i < vCount; ++i) {
        reatoon_rtx::RtxVertex& rv = dstV[i];
        const float px = pPos[i * 3 + 0], py = pPos[i * 3 + 1], pz = pPos[i * 3 + 2];
        if (isIdentity) {
            rv.pos[0] = px; rv.pos[1] = py; rv.pos[2] = pz;
        } else if (isUnitRot) {
            rv.pos[0] = px + tx; rv.pos[1] = py + ty; rv.pos[2] = pz + tz;
        } else {
            rv.pos[0] = px * m00 + py * m10 + pz * m20 + tx;
            rv.pos[1] = px * m01 + py * m11 + pz * m21 + ty;
            rv.pos[2] = px * m02 + py * m12 + pz * m22 + tz;
        }
        float nx = 0.0f, ny = 1.0f, nz = 0.0f;
        if (pNorm) {
            float sx = pNorm[i * 3 + 0], sy = pNorm[i * 3 + 1], sz = pNorm[i * 3 + 2];
            if (isUnitRot) {
                nx = sx; ny = sy; nz = sz;
            } else {
                nx = sx * n00 + sy * n10 + sz * n20;
                ny = sx * n01 + sy * n11 + sz * n21;
                nz = sx * n02 + sy * n12 + sz * n22;
            }
            float lenSq = nx * nx + ny * ny + nz * nz;
            if (lenSq > 1e-16f) {
                float inv = 1.0f / std::sqrt(lenSq);
                nx *= inv; ny *= inv; nz *= inv;
            } else {
                nx = 0.0f; ny = 1.0f; nz = 0.0f;
            }
        }
        rv.setNormal(nx, ny, nz);
        const float u0 = pUv0 ? pUv0[i * 2 + 0] : 0.0f;
        const float v0 = pUv0 ? pUv0[i * 2 + 1] : 0.0f;
        rv.uv[0] = u0; rv.uv[1] = v0;
        rv.setUv1(pUv1 ? pUv1[i * 2 + 0] : u0, pUv1 ? pUv1[i * 2 + 1] : v0);
    }

    size_t totalTris = 0;
    static std::vector<uint32_t> sSmIdx;
    for (size_t k = 0; k < idxDescs.size(); ++k) {
        const unsigned primCount = extractor.primitiveCount(idxDescs[k]);
        if (primCount == 0u) continue;
        const unsigned minCount = MGeometryExtractor::minimumBufferSize(primCount, MGeometry::kTriangles);
        if (minCount < 3u) continue;
        sSmIdx.resize(minCount);
        if (!extractor.populateIndexBuffer(sSmIdx.data(), primCount, idxDescs[k])) continue;

        const int matIdx = descMats[k];
        const auto& mat = materials[matIdx];
        const bool isNonOpaque = (mat.opacity < 0.995f) || (mat.opacityTexIdx >= 0);
        auto& dstIdx = isNonOpaque ? grp.nonOpaqueIndices : grp.opaqueIndices;
        auto& dstMat = isNonOpaque ? grp.nonOpaqueTriMats : grp.opaqueTriMats;
        const uint32_t packedMat = (objId << 16u) | (static_cast<uint32_t>(matIdx) & 0xFFFFu);

        const size_t nTris = static_cast<size_t>(minCount) / 3u;
        dstIdx.reserve(dstIdx.size() + nTris * 3u);
        dstMat.reserve(dstMat.size() + nTris);
        for (size_t t = 0; t < nTris; ++t) {
            const uint32_t i0 = sSmIdx[t * 3 + 0];
            const uint32_t i1 = sSmIdx[t * 3 + 1];
            const uint32_t i2 = sSmIdx[t * 3 + 2];
            if (i0 >= vCount || i1 >= vCount || i2 >= vCount) continue;
            dstIdx.push_back(startVertOffset + i0);
            dstIdx.push_back(startVertOffset + i1);
            dstIdx.push_back(startVertOffset + i2);
            dstMat.push_back(packedMat);
            ++totalTris;
        }
    }

    if (totalTris == 0) {
        grp.vertices.resize(startVertOffset);
        return false;
    }

    if (outBind) {
        outBind->dagPath = path;
        outBind->numPts = nCagePts;
        outBind->numPolys = nCagePolys;
        outBind->localVertOffset = startVertOffset;
        outBind->vertCount = static_cast<uint32_t>(vCount);
        outBind->isSmoothMesh = true;
        outBind->smoothSig = smoothSig;
        outBind->lastUvHash = computeMeshUvHash(fnMesh, usedUvSet0, usedUvSet1, nullptr, nullptr, nullptr, nullptr);
        outBind->rawNormMode = 0u;
        outBind->rawNormCount = 0u;
        outBind->uvSet0 = usedUvSet0;
        outBind->uvSet1 = usedUvSet1;
        outBind->cornerVertIds.clear();
        outBind->cornerNormIds.clear();
        outBind->cornerRawNormIds.clear();
        outBind->cornerUvIds.clear();
        outBind->cornerUv1Ids.clear();
        outBind->dispMode = 0;
        outBind->isDisplacedSubdiv = false;
        outBind->dispScalar.clear();
        outBind->dispVec.clear();
    }
    applyGeometricDisplacementToExtractedMesh(path, worldMat, true, grp, startVertOffset, startOpaqueIdx, startNonOpaqueIdx, outBind);
    return true;
}

// O(F) direct instObjGroups/objectGroups shader lookup replacing MFnMesh::getConnectedShaders().
// Maya's getConnectedShaders() has an O(F^2) blowup (~75s on 400K faces) when a mesh has
// uncompacted groupParts.inputComponents (e.g. immediately after Mesh > Separate with History ON).
// Reading instObjGroups[instance] and objectGroups[k].objectGrpCompList directly is read-only,
// 100% semantically identical (filtering empty/overwritten slots), and runs in ~1ms on 400K faces.
static bool getMeshConnectedShadersFast(
    const MDagPath& path,
    int nPoly,
    MObjectArray& outEngines,
    MIntArray& outFaceSgIds,
    bool needFaceIds = true,
    bool* outAllSingleFull = nullptr
) {
    outEngines.clear();
    outFaceSgIds.clear();
    if (outAllSingleFull) *outAllSingleFull = false;
    if (nPoly <= 0) return true;

    MStatus st;
    const unsigned instIdx = path.instanceNumber(&st);
    if (!st) return false;
    MFnDependencyNode dep(path.node(), &st);
    if (!st) return false;

    MPlug iogArr = dep.findPlug("instObjGroups", false, &st);
    if (!st) return false;

    MIntArray existingIdx;
    if (!iogArr.getExistingArrayAttributeIndices(existingIdx, &st)) return true;
    bool hasInst = false;
    for (unsigned ei = 0; ei < existingIdx.length(); ++ei) {
        if (existingIdx[ei] == static_cast<int>(instIdx)) {
            hasInst = true;
            break;
        }
    }
    if (!hasInst) return true;

    MPlug iogElem = iogArr.elementByLogicalIndex(instIdx, &st);
    if (!st) return false;

    MObject wholeSg;
    {
        MPlugArray conns;
        if (iogElem.connectedTo(conns, false, true, &st)) {
            for (unsigned ci = 0; ci < conns.length(); ++ci) {
                MObject dstNode = conns[ci].node();
                if (dstNode.hasFn(MFn::kShadingEngine)) {
                    wholeSg = dstNode;
                    break;
                }
            }
        }
    }

    struct OgEntry {
        MObject sg;
        MPlug compListPlug;
    };
    std::vector<OgEntry> ogEntries;
    MObject attrOg = dep.attribute("objectGroups", &st);
    MPlug ogArr = (st && !attrOg.isNull()) ? iogElem.child(attrOg, &st) : iogElem.child(0, &st);
    MObject attrCompList;
    if (st) {
        MStatus clAttrSt;
        attrCompList = dep.attribute("objectGrpCompList", &clAttrSt);
        const unsigned nEl = ogArr.evaluateNumElements(&st);
        if (st && nEl > 0u) {
            ogEntries.reserve(nEl);
            for (unsigned k = 0; k < nEl; ++k) {
                MPlug og = ogArr.elementByPhysicalIndex(k, &st);
                if (!st) continue;
                MPlugArray ogConns;
                if (!og.connectedTo(ogConns, false, true, &st)) continue;
                MObject ogSg;
                for (unsigned ci = 0; ci < ogConns.length(); ++ci) {
                    MObject dn = ogConns[ci].node();
                    if (dn.hasFn(MFn::kShadingEngine)) {
                        ogSg = dn;
                        break;
                    }
                }
                if (!ogSg.isNull()) {
                    MStatus cSt;
                    MPlug compPlug = (!attrCompList.isNull()) ? og.child(attrCompList, &cSt) : og.child(0, &cSt);
                    if (cSt) {
                        ogEntries.push_back({ ogSg, compPlug });
                    }
                }
            }
        }
    }

    // Fast path 1: whole-mesh SG only (no per-face objectGroups connected to any SG)
    if (ogEntries.empty()) {
        if (!wholeSg.isNull()) {
            outEngines.append(wholeSg);
            if (outAllSingleFull) {
                *outAllSingleFull = true;
            } else if (needFaceIds) {
                outFaceSgIds.setLength(static_cast<unsigned>(nPoly));
                for (int fi = 0; fi < nPoly; ++fi) outFaceSgIds[static_cast<unsigned>(fi)] = 0;
            }
        }
        return true;
    }

    // Fast path 2: engines-only query when there is a single objectGroup SG and no whole-mesh SG
    if (!needFaceIds && ogEntries.size() == 1u && wholeSg.isNull()) {
        MStatus clSt;
        MObject clObj = ogEntries[0].compListPlug.asMObject(&clSt);
        if (clSt && !clObj.isNull() && clObj.hasFn(MFn::kComponentListData)) {
            MFnComponentListData fnCl(clObj, &clSt);
            if (clSt) {
                for (unsigned li = 0; li < fnCl.length(); ++li) {
                    MObject comp = fnCl[li];
                    if (comp.hasFn(MFn::kMeshPolygonComponent) && comp.hasFn(MFn::kSingleIndexedComponent)) {
                        MFnSingleIndexedComponent fnSc(comp, &clSt);
                        if (clSt && (fnSc.isComplete(&clSt) || fnSc.elementCount(&clSt) > 0)) {
                            outEngines.append(ogEntries[0].sg);
                            return true;
                        }
                    }
                }
            }
        }
        return true;
    }

    // Full O(F) resolution: handles polySeparate, multi-SG, empty/stale objectGroups, and overlaps identically to Maya.
    static thread_local std::vector<int> sFaceIds;
    sFaceIds.assign(static_cast<size_t>(nPoly), -1);
    std::vector<MObject> rawEngines;
    rawEngines.reserve(ogEntries.size() + 1u);

    auto getOrAddSlot = [&](const MObject& sgObj) -> int {
        for (size_t i = 0; i < rawEngines.size(); ++i) {
            if (rawEngines[i] == sgObj) return static_cast<int>(i);
        }
        int s = static_cast<int>(rawEngines.size());
        rawEngines.push_back(sgObj);
        return s;
    };

    for (auto& entry : ogEntries) {
        MStatus clSt;
        MObject clObj = entry.compListPlug.asMObject(&clSt);
        if (!clSt || clObj.isNull() || !clObj.hasFn(MFn::kComponentListData)) continue;
        MFnComponentListData fnCl(clObj, &clSt);
        if (!clSt) continue;
        int slot = -1;
        for (unsigned li = 0; li < fnCl.length(); ++li) {
            MObject comp = fnCl[li];
            if (!comp.hasFn(MFn::kMeshPolygonComponent) || !comp.hasFn(MFn::kSingleIndexedComponent)) continue;
            MFnSingleIndexedComponent fnSc(comp, &clSt);
            if (!clSt) continue;
            if (fnSc.isComplete(&clSt)) {
                if (slot < 0) slot = getOrAddSlot(entry.sg);
                std::fill(sFaceIds.begin(), sFaceIds.end(), slot);
            } else {
                const int elCnt = fnSc.elementCount(&clSt);
                if (!clSt || elCnt <= 0) continue;
                MIntArray elems;
                if (!fnSc.getElements(elems)) continue;
                const unsigned nElems = elems.length();
                for (unsigned ei = 0; ei < nElems; ++ei) {
                    const int fi = elems[ei];
                    if (fi >= 0 && fi < nPoly) {
                        if (slot < 0) slot = getOrAddSlot(entry.sg);
                        sFaceIds[static_cast<size_t>(fi)] = slot;
                    }
                }
            }
        }
    }

    if (!wholeSg.isNull()) {
        int wholeSlot = -1;
        for (int fi = 0; fi < nPoly; ++fi) {
            if (sFaceIds[static_cast<size_t>(fi)] < 0) {
                if (wholeSlot < 0) wholeSlot = getOrAddSlot(wholeSg);
                sFaceIds[static_cast<size_t>(fi)] = wholeSlot;
            }
        }
    }

    if (rawEngines.empty()) return true;

    std::vector<int> slotCounts(rawEngines.size(), 0);
    for (int fi = 0; fi < nPoly; ++fi) {
        const int s = sFaceIds[static_cast<size_t>(fi)];
        if (s >= 0 && static_cast<size_t>(s) < slotCounts.size()) {
            ++slotCounts[static_cast<size_t>(s)];
        }
    }

    std::vector<int> remap(rawEngines.size(), -1);
    int activeSingleCount = 0;
    for (size_t i = 0; i < rawEngines.size(); ++i) {
        if (slotCounts[i] > 0) {
            remap[i] = static_cast<int>(outEngines.length());
            outEngines.append(rawEngines[i]);
            activeSingleCount = slotCounts[i];
        }
    }

    if (outEngines.length() == 1u && activeSingleCount == nPoly) {
        if (outAllSingleFull) {
            *outAllSingleFull = true;
            return true;
        }
        if (needFaceIds) {
            outFaceSgIds.setLength(static_cast<unsigned>(nPoly));
            for (int fi = 0; fi < nPoly; ++fi) outFaceSgIds[static_cast<unsigned>(fi)] = 0;
        }
        return true;
    }

    if (needFaceIds) {
        outFaceSgIds.setLength(static_cast<unsigned>(nPoly));
        for (int fi = 0; fi < nPoly; ++fi) {
            const int s = sFaceIds[static_cast<size_t>(fi)];
            outFaceSgIds[static_cast<unsigned>(fi)] = (s >= 0 && static_cast<size_t>(s) < remap.size()) ? remap[static_cast<size_t>(s)] : -1;
        }
    }
    return true;
}

static bool extractMeshToRtxGroup(
    const MDagPath& path,
    int fullMatIdx,
    const std::vector<MeshMaterialLookup::FaceRangeBucket>* partialBuckets,
    const std::vector<reatoon_rtx::RtxMaterial>& materials,
    reatoon_rtx::RtxGeometryGroup& grp,
    RtxDynMeshBinding* outBind = nullptr,
    const MMatrix* customWorldMat = nullptr,
    uint32_t objId = 0u
) {
    // When Smooth Mesh Preview reflection is enabled and this mesh has Maya Smooth Mesh Preview active
    // (displaySmoothMesh != 0, i.e. 2 or 3 key), extract the exact Maya OpenSubdiv smooth mesh.
    // Meshes with displaySmoothMesh == 0 (1 key) bypass this completely with zero overhead!
    if (gRtxSmoothMeshEnabled) {
        const int smoothSig = readMeshSmoothSig(path.node());
        if (smoothSig != 0) {
            if (extractSmoothMeshToRtxGroup(path, smoothSig, fullMatIdx, partialBuckets, materials, grp, outBind, customWorldMat, objId)) {
                return true;
            }
        }
    }

    MStatus st;
    MFnMesh fnMesh(path, &st);
    if (!st) return false;

    int numPolys = fnMesh.numPolygons(&st);
    if (!st || numPolys <= 0) return false;

    MMatrix worldMat = customWorldMat ? *customWorldMat : path.inclusiveMatrix(&st);
    if (!customWorldMat && !st) worldMat.setToIdentity();

    // Bulk object-space points via zero-copy getRawPoints -> transform once to world space (with identity/unit-rot fast path!)
    const float* rawPts = fnMesh.getRawPoints(&st);
    const unsigned nPts = static_cast<unsigned>(fnMesh.numVertices(&st));
    if (!st || !rawPts || nPts == 0) return false;

    static std::vector<float> sExtWPts;
    static std::vector<float> sExtWNorms;
    const double* wm = &worldMat.matrix[0][0];
    const float m00 = static_cast<float>(wm[0]), m01 = static_cast<float>(wm[1]), m02 = static_cast<float>(wm[2]);
    const float m10 = static_cast<float>(wm[4]), m11 = static_cast<float>(wm[5]), m12 = static_cast<float>(wm[6]);
    const float m20 = static_cast<float>(wm[8]), m21 = static_cast<float>(wm[9]), m22 = static_cast<float>(wm[10]);
    const float tx  = static_cast<float>(wm[12]), ty = static_cast<float>(wm[13]), tz = static_cast<float>(wm[14]);
    const bool isUnitRot =
        (std::fabs(m00 - 1.0f) < 1e-6f && std::fabs(m11 - 1.0f) < 1e-6f && std::fabs(m22 - 1.0f) < 1e-6f &&
         std::fabs(m01) < 1e-6f && std::fabs(m02) < 1e-6f &&
         std::fabs(m10) < 1e-6f && std::fabs(m12) < 1e-6f &&
         std::fabs(m20) < 1e-6f && std::fabs(m21) < 1e-6f);
    const bool isIdentity = isUnitRot && (std::fabs(tx) < 1e-6f && std::fabs(ty) < 1e-6f && std::fabs(tz) < 1e-6f);

    const float* wPtsPtr = rawPts;
    if (!isIdentity) {
        sExtWPts.resize(static_cast<size_t>(nPts) * 3u);
        float* wp = sExtWPts.data();
        if (isUnitRot) {
            for (unsigned i = 0; i < nPts; ++i) {
                wp[i * 3 + 0] = rawPts[i * 3 + 0] + tx;
                wp[i * 3 + 1] = rawPts[i * 3 + 1] + ty;
                wp[i * 3 + 2] = rawPts[i * 3 + 2] + tz;
            }
        } else {
            for (unsigned i = 0; i < nPts; ++i) {
                float x = rawPts[i * 3 + 0], y = rawPts[i * 3 + 1], z = rawPts[i * 3 + 2];
                wp[i * 3 + 0] = x * m00 + y * m10 + z * m20 + tx;
                wp[i * 3 + 1] = x * m01 + y * m11 + z * m21 + ty;
                wp[i * 3 + 2] = x * m02 + y * m12 + z * m22 + tz;
            }
        }
        wPtsPtr = wp;
    }

    MIntArray polyCounts, polyVerts;
    if (!fnMesh.getVertices(polyCounts, polyVerts)) return false;

    // Check if mesh has any n-gons (>4 verts); 99% of meshes are pure tris/quads and skip getTriangles() completely!
    bool hasNgon = false;
    for (unsigned f = 0; f < polyCounts.length(); ++f) {
        if (polyCounts[f] > 4) { hasNgon = true; break; }
    }
    MIntArray triCounts, triVerts;
    if (hasNgon) {
        if (!fnMesh.getTriangles(triCounts, triVerts) || triVerts.length() < 3) return false;
    }

    // Bulk normals via getNormals(MSpace::kObject) — ALWAYS indexed 1:1 by getNormalIds() (getRawNormals is face-vertex order and corrupts hard edges!)
    MFloatVectorArray objNorms;
    MIntArray normCounts, normIds;
    bool hasNorms = static_cast<bool>(fnMesh.getNormals(objNorms, MSpace::kObject)) &&
                    objNorms.length() > 0 &&
                    static_cast<bool>(fnMesh.getNormalIds(normCounts, normIds)) &&
                    normCounts.length() == static_cast<unsigned>(numPolys);
    const unsigned nNorms = hasNorms ? objNorms.length() : 0u;
    // Self-verifying check for zero-copy MFnMesh::getRawNormals() (face-vertex order, 0.001ms vs 2.5ms getNormals!)
    uint8_t detectedRawNormMode = 0u;
    uint32_t detectedRawNormCount = 0u;
    if (hasNorms && outBind && normIds.length() > 0u && nNorms > 0u) {
        MStatus rnSt;
        const int rawNumNormals = fnMesh.numNormals(&rnSt);
        const float* rawN = (rnSt && rawNumNormals >= static_cast<int>(nNorms)) ? fnMesh.getRawNormals(&rnSt) : nullptr;
        if (rnSt && rawN) {
            const unsigned nFV = normIds.length();
            // Mode 2: check if getRawNormals is indexed directly by normIds (0..nNorms-1) — ALWAYS bounds-safe!
            {
                const unsigned nProbes[4] = { 0u, nNorms / 3u, (nNorms * 2u) / 3u, nNorms - 1u };
                bool nidMatch = true;
                for (unsigned p : nProbes) {
                    const MFloatVector& ov = objNorms[p];
                    const float* rn = rawN + static_cast<size_t>(p) * 3u;
                    if (std::fabs(rn[0] - ov.x) > 2e-3f || std::fabs(rn[1] - ov.y) > 2e-3f || std::fabs(rn[2] - ov.z) > 2e-3f) {
                        nidMatch = false;
                        break;
                    }
                }
                if (nidMatch) {
                    detectedRawNormMode = 2u;
                    detectedRawNormCount = nNorms;
                }
            }
            // Mode 1: face-vertex order ONLY when rawNormals buffer actually has >= nFV elements!
            if (detectedRawNormMode == 0u && static_cast<unsigned>(rawNumNormals) >= nFV) {
                const unsigned probes[4] = { 0u, nFV / 3u, (nFV * 2u) / 3u, nFV - 1u };
                bool fvMatch = true;
                for (unsigned p : probes) {
                    int nid = normIds[p];
                    if (nid < 0 || static_cast<unsigned>(nid) >= nNorms) { fvMatch = false; break; }
                    const MFloatVector& ov = objNorms[nid];
                    const float* rn = rawN + static_cast<size_t>(p) * 3u;
                    if (std::fabs(rn[0] - ov.x) > 2e-3f || std::fabs(rn[1] - ov.y) > 2e-3f || std::fabs(rn[2] - ov.z) > 2e-3f) {
                        fvMatch = false;
                        break;
                    }
                }
                if (fvMatch) {
                    detectedRawNormMode = 1u;
                    detectedRawNormCount = nFV;
                }
            }
        }
    }
    const float* wNormsPtr = nullptr;
    size_t wNormsCount = 0u;
    if (hasNorms) {
        wNormsCount = static_cast<size_t>(nNorms);
        sExtWNorms.resize(static_cast<size_t>(nNorms) * 3u);
        float* wn = sExtWNorms.data();
        objNorms.get(reinterpret_cast<float(*)[3]>(wn));
        if (!isUnitRot) {
            MMatrix normalMat = worldMat.inverse().transpose();
            const double* nm = &normalMat.matrix[0][0];
            const float n00 = static_cast<float>(nm[0]), n01 = static_cast<float>(nm[1]), n02 = static_cast<float>(nm[2]);
            const float n10 = static_cast<float>(nm[4]), n11 = static_cast<float>(nm[5]), n12 = static_cast<float>(nm[6]);
            const float n20 = static_cast<float>(nm[8]), n21 = static_cast<float>(nm[9]), n22 = static_cast<float>(nm[10]);
            for (unsigned i = 0; i < nNorms; ++i) {
                float nx = wn[i * 3 + 0], ny = wn[i * 3 + 1], nz = wn[i * 3 + 2];
                float rx = nx * n00 + ny * n10 + nz * n20;
                float ry = nx * n01 + ny * n11 + nz * n21;
                float rz = nx * n02 + ny * n12 + nz * n22;
                float lenSq = rx * rx + ry * ry + rz * rz;
                if (lenSq > 1e-16f) { float inv = 1.0f / std::sqrt(lenSq); rx *= inv; ry *= inv; rz *= inv; }
                else { rx = 0.0f; ry = 1.0f; rz = 0.0f; }
                wn[i * 3 + 0] = rx;
                wn[i * 3 + 1] = ry;
                wn[i * 3 + 2] = rz;
            }
        }
        wNormsPtr = wn;
    }

    // Bulk UVs: fast path for common 1-UV-set meshes (zero extra array copies!), dual-UV support for uv1
    MFloatArray uArr, vArr, uArr1, vArr1;
    MIntArray uvCounts, uvIds, uvCounts1, uvIds1;
    std::string usedUvSet0, usedUvSet1;
    bool hasUvs = false;
    bool hasUvs1 = false;
    {
        MStringArray uvSetNames;
        fnMesh.getUVSetNames(uvSetNames);
        if (uvSetNames.length() <= 1u) {
            const MString* sn = (uvSetNames.length() == 1u) ? &uvSetNames[0] : nullptr;
            hasUvs = static_cast<bool>(fnMesh.getUVs(uArr, vArr, sn)) &&
                     static_cast<bool>(fnMesh.getAssignedUVs(uvCounts, uvIds, sn)) &&
                     uArr.length() > 0 && uvIds.length() > 0 && uvCounts.length() == static_cast<unsigned>(numPolys);
            if (hasUvs && sn) usedUvSet0 = sn->asChar();
        } else {
            for (unsigned ui = 0; ui < uvSetNames.length(); ++ui) {
                MFloatArray tmpU, tmpV;
                MIntArray tmpCounts, tmpIds;
                if (fnMesh.getUVs(tmpU, tmpV, &uvSetNames[ui]) &&
                    fnMesh.getAssignedUVs(tmpCounts, tmpIds, &uvSetNames[ui]) &&
                    tmpU.length() > 0 && tmpIds.length() > 0 && tmpCounts.length() == static_cast<unsigned>(numPolys)) {
                    if (!hasUvs) {
                        uArr = tmpU; vArr = tmpV;
                        uvCounts = tmpCounts; uvIds = tmpIds;
                        usedUvSet0 = uvSetNames[ui].asChar();
                        hasUvs = true;
                    } else if (!hasUvs1) {
                        uArr1 = tmpU; vArr1 = tmpV;
                        uvCounts1 = tmpCounts; uvIds1 = tmpIds;
                        usedUvSet1 = uvSetNames[ui].asChar();
                        hasUvs1 = true;
                        break;
                    }
                }
            }
            if (!hasUvs) {
                hasUvs = static_cast<bool>(fnMesh.getUVs(uArr, vArr)) &&
                         static_cast<bool>(fnMesh.getAssignedUVs(uvCounts, uvIds)) &&
                         uArr.length() > 0 && uvIds.length() > 0 && uvCounts.length() == static_cast<unsigned>(numPolys);
            }
        }
    }

    auto hashUvArraysLocal = [](const float* pu, const float* pv, unsigned n, uint64_t seed) -> uint64_t {
        uint64_t h = seed ^ (static_cast<uint64_t>(n) * 0x9e3779b97f4a7c15ULL);
        for (unsigned i = 0; i < n; ++i) {
            uint32_t bu = 0, bv = 0;
            float fu = pu[i], fv = pv[i];
            if (fu == 0.0f) fu = 0.0f;
            if (fv == 0.0f) fv = 0.0f;
            std::memcpy(&bu, &fu, 4);
            std::memcpy(&bv, &fv, 4);
            uint64_t packed = (static_cast<uint64_t>(bu) << 32) | static_cast<uint64_t>(bv);
            h ^= packed + 0x9e3779b97f4a7c15ULL + (h << 6) + (h >> 2);
        }
        return h;
    };
    // Bulk copy Maya MIntArray/MFloatArray into contiguous raw buffers (eliminates ~370K OpenMaya.dll operator[] calls!)
    static std::vector<int> sPolyCounts, sPolyVerts, sTriCounts, sTriVerts, sNormCounts, sNormIds, sUvCounts, sUvIds, sUvCounts1, sUvIds1;
    static std::vector<float> sU0, sV0, sU1, sV1;
    const unsigned nPolyCounts = polyCounts.length();
    const unsigned nPolyVerts = polyVerts.length();
    sPolyCounts.resize(nPolyCounts); if (nPolyCounts) polyCounts.get(sPolyCounts.data());
    sPolyVerts.resize(nPolyVerts); if (nPolyVerts) polyVerts.get(sPolyVerts.data());
    const unsigned nTriCounts = hasNgon ? triCounts.length() : 0u;
    const unsigned nTriVerts = hasNgon ? triVerts.length() : 0u;
    if (nTriCounts) { sTriCounts.resize(nTriCounts); triCounts.get(sTriCounts.data()); }
    if (nTriVerts) { sTriVerts.resize(nTriVerts); triVerts.get(sTriVerts.data()); }
    const unsigned nNormCounts = hasNorms ? normCounts.length() : 0u;
    const unsigned nNormIds = hasNorms ? normIds.length() : 0u;
    if (nNormCounts) { sNormCounts.resize(nNormCounts); normCounts.get(sNormCounts.data()); }
    if (nNormIds) { sNormIds.resize(nNormIds); normIds.get(sNormIds.data()); }
    const unsigned nUvCounts = hasUvs ? uvCounts.length() : 0u;
    const unsigned nUvIds = hasUvs ? uvIds.length() : 0u;
    const unsigned nUvs = hasUvs ? std::min(uArr.length(), vArr.length()) : 0u;
    if (nUvCounts) { sUvCounts.resize(nUvCounts); uvCounts.get(sUvCounts.data()); }
    if (nUvIds) { sUvIds.resize(nUvIds); uvIds.get(sUvIds.data()); }
    if (nUvs) { sU0.resize(nUvs); sV0.resize(nUvs); uArr.get(sU0.data()); vArr.get(sV0.data()); }
    const unsigned nUvCounts1 = hasUvs1 ? uvCounts1.length() : 0u;
    const unsigned nUvIds1 = hasUvs1 ? uvIds1.length() : 0u;
    const unsigned nUvs1 = hasUvs1 ? std::min(uArr1.length(), vArr1.length()) : 0u;
    if (nUvCounts1) { sUvCounts1.resize(nUvCounts1); uvCounts1.get(sUvCounts1.data()); }
    if (nUvIds1) { sUvIds1.resize(nUvIds1); uvIds1.get(sUvIds1.data()); }
    if (nUvs1) { sU1.resize(nUvs1); sV1.resize(nUvs1); uArr1.get(sU1.data()); vArr1.get(sV1.data()); }

    uint64_t extractedUvHash = 0x4f1bbcdcbfa54001ULL;
    if (hasUvs && nUvs > 0u) extractedUvHash = hashUvArraysLocal(sU0.data(), sV0.data(), nUvs, extractedUvHash);
    if (hasUvs1 && nUvs1 > 0u) extractedUvHash = hashUvArraysLocal(sU1.data(), sV1.data(), nUvs1, extractedUvHash ^ 0x517cc1b727220a95ULL);

    // Optional per-face material lookup table
    std::vector<int> faceMat;
    if (fullMatIdx < 0 && partialBuckets && !partialBuckets->empty()) {
        faceMat.assign(static_cast<size_t>(numPolys), -1);
        for (const auto& pb : *partialBuckets) {
            for (int f : pb.faces) {
                if (f >= 0 && f < numPolys) faceMat[static_cast<size_t>(f)] = pb.bucketIdx;
            }
        }
    }

    unsigned triCursor = 0;
    unsigned polyCursor = 0;
    unsigned normCursor = 0;
    unsigned uvCursor = 0;
    unsigned uvCursor1 = 0;
    const int* pPolyCounts = sPolyCounts.data();
    const int* pPolyVerts = sPolyVerts.data();
    const int* pTriCounts = sTriCounts.data();
    const int* pTriVerts = sTriVerts.data();
    const int* pNormCounts = sNormCounts.data();
    const int* pNormIds = sNormIds.data();
    const int* pUvCounts = sUvCounts.data();
    const int* pUvIds = sUvIds.data();
    const int* pUvCounts1 = sUvCounts1.data();
    const int* pUvIds1 = sUvIds1.data();
    const float* pU0 = sU0.data();
    const float* pV0 = sV0.data();
    const float* pU1 = sU1.data();
    const float* pV1 = sV1.data();

    const uint32_t startVertOffset = static_cast<uint32_t>(grp.vertices.size());
    const size_t startOpaqueIdx = grp.opaqueIndices.size();
    const size_t startNonOpaqueIdx = grp.nonOpaqueIndices.size();
    if (grp.vertices.empty() && nPts > 64u) {
        const size_t estV = static_cast<size_t>(nPts) + static_cast<size_t>(nPts) / 4u;
        grp.vertices.reserve(estV);
        grp.opaqueIndices.reserve(static_cast<size_t>(numPolys) * 6u);
        grp.opaqueTriMats.reserve(static_cast<size_t>(numPolys) * 2u);
    }
    if (outBind) {
        outBind->dagPath = path;
        outBind->numPts = nPts;
        outBind->numPolys = static_cast<uint32_t>(numPolys);
        outBind->localVertOffset = startVertOffset;
        outBind->lastUvHash = extractedUvHash;
        outBind->rawNormMode = detectedRawNormMode;
        outBind->rawNormCount = detectedRawNormCount;
        outBind->isSmoothMesh = false;
        outBind->smoothSig = 0;
        outBind->uvSet0 = usedUvSet0;
        outBind->uvSet1 = usedUvSet1;
        outBind->cornerVertIds.clear();
        outBind->cornerNormIds.clear();
        outBind->cornerRawNormIds.clear();
        outBind->cornerUvIds.clear();
        outBind->cornerUv1Ids.clear();
        const size_t estCap = static_cast<size_t>(nPts) + static_cast<size_t>(nPts) / 4u;
        outBind->cornerVertIds.reserve(estCap);
        outBind->cornerNormIds.reserve(estCap);
        if (detectedRawNormMode == 1u) outBind->cornerRawNormIds.reserve(estCap);
        outBind->cornerUvIds.reserve(estCap);
        if (hasUvs1) outBind->cornerUv1Ids.reserve(estCap);
    }

    // O(1) flat-array vertex welding across shared smooth (vid, nid, uid, uid1) corners:
    // cuts smooth dynamic/static vertex counts, CPU deform scatter, and PCIe upload by ~4x with zero hash overhead!
    struct WeldKey { int32_t nid; int32_t uid; int32_t uid1; };
    static std::vector<int32_t> sFirstEmit;
    static std::vector<WeldKey> sEmitKeys;
    sFirstEmit.assign(nPts, -1);
    sEmitKeys.clear();

    auto emitCorner = [&](int vid, int loc, unsigned fNorms, unsigned fUvs, unsigned fUvs1, float gnx, float gny, float gnz) -> uint32_t {
        float nx = gnx, ny = gny, nz = gnz;
        int32_t usedNid = -1;
        int32_t usedRawNid = -1;
        if (hasNorms && wNormsPtr && loc >= 0 && static_cast<unsigned>(loc) < fNorms && (normCursor + loc) < nNormIds) {
            int nid = pNormIds[normCursor + loc];
            if (nid >= 0 && static_cast<size_t>(nid) < wNormsCount) {
                nx = wNormsPtr[static_cast<size_t>(nid) * 3u + 0u];
                ny = wNormsPtr[static_cast<size_t>(nid) * 3u + 1u];
                nz = wNormsPtr[static_cast<size_t>(nid) * 3u + 2u];
                usedNid = nid;
                usedRawNid = static_cast<int32_t>(normCursor + loc);
            }
        }
        float u = 0.0f, v = 0.0f;
        int32_t usedUid = -1;
        if (hasUvs && loc >= 0 && static_cast<unsigned>(loc) < fUvs && (uvCursor + loc) < nUvIds) {
            int uid = pUvIds[uvCursor + loc];
            if (uid >= 0 && static_cast<unsigned>(uid) < nUvs) {
                u = pU0[uid];
                v = pV0[uid];
                usedUid = uid;
            }
        }
        float u1 = u, v1 = v;
        int32_t usedUid1 = -1;
        if (hasUvs1 && loc >= 0 && static_cast<unsigned>(loc) < fUvs1 && (uvCursor1 + loc) < nUvIds1) {
            int uid1 = pUvIds1[uvCursor1 + loc];
            if (uid1 >= 0 && static_cast<unsigned>(uid1) < nUvs1) {
                u1 = pU1[uid1];
                v1 = pV1[uid1];
                usedUid1 = uid1;
            }
        }
        if (usedNid >= 0) {
            int32_t existing = sFirstEmit[static_cast<size_t>(vid)];
            if (existing >= 0) {
                const WeldKey& ek = sEmitKeys[static_cast<size_t>(existing)];
                if (ek.nid == usedNid && ek.uid == usedUid && ek.uid1 == usedUid1) {
                    return startVertOffset + static_cast<uint32_t>(existing);
                }
            }
        }
        const uint32_t newLocal = static_cast<uint32_t>(sEmitKeys.size());
        sEmitKeys.push_back({ usedNid, usedUid, usedUid1 });
        if (usedNid >= 0 && sFirstEmit[static_cast<size_t>(vid)] < 0) {
            sFirstEmit[static_cast<size_t>(vid)] = static_cast<int32_t>(newLocal);
        }
        const float* pp = &wPtsPtr[static_cast<size_t>(vid) * 3u];
        reatoon_rtx::RtxVertex rv;
        rv.pos[0] = pp[0]; rv.pos[1] = pp[1]; rv.pos[2] = pp[2];
        rv.setNormal(nx, ny, nz);
        rv.uv[0] = u; rv.uv[1] = v;
        rv.setUv1(u1, v1);
        grp.vertices.push_back(rv);
        if (outBind) {
            outBind->cornerVertIds.push_back(static_cast<uint32_t>(vid));
            outBind->cornerNormIds.push_back(usedNid);
            if (detectedRawNormMode == 1u) outBind->cornerRawNormIds.push_back(usedRawNid);
            outBind->cornerUvIds.push_back(usedUid);
            if (hasUvs1) outBind->cornerUv1Ids.push_back(usedUid1);
        }
        return startVertOffset + newLocal;
    };

    for (int f = 0; f < numPolys; ++f) {
        const unsigned fVerts = (static_cast<unsigned>(f) < nPolyCounts) ? static_cast<unsigned>(pPolyCounts[f]) : 0u;
        const unsigned fTris = hasNgon
            ? ((static_cast<unsigned>(f) < nTriCounts) ? static_cast<unsigned>(pTriCounts[f]) : 0u)
            : ((fVerts >= 3u) ? (fVerts - 2u) : 0u);
        const unsigned fNorms = (hasNorms && static_cast<unsigned>(f) < nNormCounts) ? static_cast<unsigned>(pNormCounts[f]) : 0u;
        const unsigned fUvs = (hasUvs && static_cast<unsigned>(f) < nUvCounts) ? static_cast<unsigned>(pUvCounts[f]) : 0u;
        const unsigned fUvs1 = (hasUvs1 && static_cast<unsigned>(f) < nUvCounts1) ? static_cast<unsigned>(pUvCounts1[f]) : 0u;

        int matIdx = (fullMatIdx >= 0) ? fullMatIdx : (!faceMat.empty() ? faceMat[static_cast<size_t>(f)] : -1);
        if (fTris > 0 && matIdx >= 0 && static_cast<size_t>(matIdx) < materials.size()) {
            const auto& mat = materials[matIdx];
            bool isNonOpaque = (mat.opacity < 0.995f) || (mat.opacityTexIdx >= 0);
            auto& dstIdx = isNonOpaque ? grp.nonOpaqueIndices : grp.opaqueIndices;
            auto& dstMat = isNonOpaque ? grp.nonOpaqueTriMats : grp.opaqueTriMats;
            const uint32_t packedMat = (objId << 16u) | (static_cast<uint32_t>(matIdx) & 0xFFFFu);

            if (fVerts <= 4u) {
                // Fast path for triangles & quads (even on meshes containing n-gons!): emit/weld vertices and index directly!
                if (polyCursor + fVerts <= nPolyVerts && fVerts >= 3u) {
                int v0 = pPolyVerts[polyCursor + 0];
                int v1 = pPolyVerts[polyCursor + 1];
                int v2 = pPolyVerts[polyCursor + 2];
                if (v0 >= 0 && static_cast<unsigned>(v0) < nPts &&
                    v1 >= 0 && static_cast<unsigned>(v1) < nPts &&
                    v2 >= 0 && static_cast<unsigned>(v2) < nPts) {
                    float gnx = 0.0f, gny = 1.0f, gnz = 0.0f;
                    if (!(hasNorms && wNormsPtr && fNorms >= fVerts)) {
                        const float* p0 = &wPtsPtr[static_cast<size_t>(v0) * 3u];
                        const float* p1 = &wPtsPtr[static_cast<size_t>(v1) * 3u];
                        const float* p2 = &wPtsPtr[static_cast<size_t>(v2) * 3u];
                        float e1x = p1[0] - p0[0], e1y = p1[1] - p0[1], e1z = p1[2] - p0[2];
                        float e2x = p2[0] - p0[0], e2y = p2[1] - p0[1], e2z = p2[2] - p0[2];
                        gnx = e1y * e2z - e1z * e2y;
                        gny = e1z * e2x - e1x * e2z;
                        gnz = e1x * e2y - e1y * e2x;
                        float gLen = std::sqrt(gnx * gnx + gny * gny + gnz * gnz);
                        if (gLen > 1e-8f) { float inv = 1.0f / gLen; gnx *= inv; gny *= inv; gnz *= inv; }
                        else { gnx = 0.0f; gny = 1.0f; gnz = 0.0f; }
                    }

                    if (fVerts == 3u) {
                        uint32_t i0 = emitCorner(v0, 0, fNorms, fUvs, fUvs1, gnx, gny, gnz);
                        uint32_t i1 = emitCorner(v1, 1, fNorms, fUvs, fUvs1, gnx, gny, gnz);
                        uint32_t i2 = emitCorner(v2, 2, fNorms, fUvs, fUvs1, gnx, gny, gnz);
                        dstIdx.push_back(i0); dstIdx.push_back(i1); dstIdx.push_back(i2);
                        dstMat.push_back(packedMat);
                    } else if (fVerts == 4u) {
                        int v3 = pPolyVerts[polyCursor + 3];
                        if (v3 >= 0 && static_cast<unsigned>(v3) < nPts) {
                            uint32_t i0 = emitCorner(v0, 0, fNorms, fUvs, fUvs1, gnx, gny, gnz);
                            uint32_t i1 = emitCorner(v1, 1, fNorms, fUvs, fUvs1, gnx, gny, gnz);
                            uint32_t i2 = emitCorner(v2, 2, fNorms, fUvs, fUvs1, gnx, gny, gnz);
                            uint32_t i3 = emitCorner(v3, 3, fNorms, fUvs, fUvs1, gnx, gny, gnz);
                            dstIdx.push_back(i0); dstIdx.push_back(i1); dstIdx.push_back(i2);
                            dstMat.push_back(packedMat);
                            dstIdx.push_back(i0); dstIdx.push_back(i2); dstIdx.push_back(i3);
                            dstMat.push_back(packedMat);
                        }
                    }
                }
                }
            } else {
                const bool needGeoNorm = !(hasNorms && wNormsPtr && fNorms >= fVerts);
                for (unsigned t = 0; t < fTris; ++t) {
                    unsigned ti = (triCursor + t) * 3u;
                    if (ti + 2 >= nTriVerts) break;
                    int vIds[3] = { pTriVerts[ti], pTriVerts[ti + 1], pTriVerts[ti + 2] };
                    if (vIds[0] < 0 || static_cast<unsigned>(vIds[0]) >= nPts ||
                        vIds[1] < 0 || static_cast<unsigned>(vIds[1]) >= nPts ||
                        vIds[2] < 0 || static_cast<unsigned>(vIds[2]) >= nPts) continue;
                    float gnx = 0.0f, gny = 1.0f, gnz = 0.0f;
                    if (needGeoNorm) {
                        const float* p0 = &wPtsPtr[static_cast<size_t>(vIds[0]) * 3u];
                        const float* p1 = &wPtsPtr[static_cast<size_t>(vIds[1]) * 3u];
                        const float* p2 = &wPtsPtr[static_cast<size_t>(vIds[2]) * 3u];
                        float e1x = p1[0] - p0[0], e1y = p1[1] - p0[1], e1z = p1[2] - p0[2];
                        float e2x = p2[0] - p0[0], e2y = p2[1] - p0[1], e2z = p2[2] - p0[2];
                        gnx = e1y * e2z - e1z * e2y;
                        gny = e1z * e2x - e1x * e2z;
                        gnz = e1x * e2y - e1y * e2x;
                        float gLen = std::sqrt(gnx * gnx + gny * gny + gnz * gnz);
                        if (gLen > 1e-8f) { float inv = 1.0f / gLen; gnx *= inv; gny *= inv; gnz *= inv; }
                        else { gnx = 0.0f; gny = 1.0f; gnz = 0.0f; }
                    }

                    uint32_t triIdx[3];
                    for (int c = 0; c < 3; ++c) {
                        int vid = vIds[c];
                        int loc = -1;
                        const unsigned maxK = (polyCursor < nPolyVerts) ? std::min(fVerts, nPolyVerts - polyCursor) : 0u;
                        for (unsigned k = 0; k < maxK; ++k) {
                            if (pPolyVerts[polyCursor + k] == vid) { loc = static_cast<int>(k); break; }
                        }
                        triIdx[c] = emitCorner(vid, loc, fNorms, fUvs, fUvs1, gnx, gny, gnz);
                    }
                    dstIdx.push_back(triIdx[0]); dstIdx.push_back(triIdx[1]); dstIdx.push_back(triIdx[2]);
                    dstMat.push_back(packedMat);
                }
            }
        }

        triCursor += fTris;
        polyCursor += fVerts;
        normCursor += fNorms;
        uvCursor += fUvs;
        uvCursor1 += fUvs1;
    }
    if (outBind) {
        outBind->vertCount = static_cast<uint32_t>(grp.vertices.size()) - startVertOffset;
        outBind->dispMode = 0;
        outBind->isDisplacedSubdiv = false;
        outBind->dispScalar.clear();
        outBind->dispVec.clear();
    }
    applyGeometricDisplacementToExtractedMesh(path, worldMat, false, grp, startVertOffset, startOpaqueIdx, startNonOpaqueIdx, outBind);
    if (outBind) {
        outBind->vertCount = static_cast<uint32_t>(grp.vertices.size()) - startVertOffset;
    }
    return true;
}

// Classifies a Maya mesh's animation type with zero user setup:
//   0 = Static (baked into mega static BLAS)
//   1 = Rigid transform/joint/visibility animated (per-mesh local BLAS + 0.1ms TLAS matrix/mask update!)
//   2 = Truly deforming (skinCluster / blendShape / Alembic / nCloth -> CPU vertex refit)
static int classifyMeshMotion(const MDagPath& path) {
    MStatus st;
    MFnDependencyNode fn(path.node(), &st);
    if (!st) return 0;
    MPlug inPlug = fn.findPlug("inMesh", true, &st);
    if (st && inPlug.isDestination()) {
        MItDependencyGraph it(
            inPlug,
            MFn::kInvalid,
            MItDependencyGraph::kUpstream,
            MItDependencyGraph::kBreadthFirst,
            MItDependencyGraph::kNodeLevel,
            &st
        );
        if (st) {
            int visited = 0;
            for (; !it.isDone() && visited < 32; it.next(), ++visited) {
                MObject cur = it.currentItem();
                if (cur == path.node()) continue;
                MFnDependencyNode fnCur(cur, &st);
                if (!st) continue;
                MString tn = fnCur.typeName();
                if (cur.hasFn(MFn::kGeometryFilt) && tn != "tweak") return 2;
                if (cur.hasFn(MFn::kAnimCurve) || cur.hasFn(MFn::kExpression) || cur.hasFn(MFn::kTime)) return 2;
                if (tn == "AlembicNode" || tn == "cacheFile" || tn == "nCloth" || tn == "nRigid" ||
                    tn == "bifrostGeoToMaya" || tn == "usdProxyShape" || tn == "gpuCache" ||
                    tn == "MASH_Repro" || tn == "MASH_Waiter") {
                    return 2;
                }
            }
        }
    }
    // Rigid transform-animated / joint-parented / visibility-animated meshes -> TLAS instance fast-path!
    MFnMesh fnMesh(path, &st);
    if (st && fnMesh.numPolygons(&st) <= 150000) {
        auto isPlugDrivenByAnim = [](const MFnDependencyNode& fnd, const char* attrName) -> bool {
            MStatus ps;
            MPlug p = fnd.findPlug(attrName, true, &ps);
            if (!ps) return false;
            if (p.isDestination()) return true;
            if (p.isCompound()) {
                for (unsigned ci = 0; ci < p.numChildren(); ++ci) {
                    if (p.child(ci).isDestination()) return true;
                }
            }
            return false;
        };
        if (isPlugDrivenByAnim(fn, "visibility")) return 1;
        MDagPath anc = path;
        while (anc.length() > 1u) {
            if (!anc.pop()) break;
            MObject aObj = anc.node();
            if (aObj.hasFn(MFn::kJoint)) return 1;
            MFnDependencyNode fnAnc(aObj, &st);
            if (!st) continue;
            if (isPlugDrivenByAnim(fnAnc, "translate") ||
                isPlugDrivenByAnim(fnAnc, "rotate") ||
                isPlugDrivenByAnim(fnAnc, "scale") ||
                isPlugDrivenByAnim(fnAnc, "offsetParentMatrix") ||
                isPlugDrivenByAnim(fnAnc, "visibility")) {
                return 1;
            }
        }
    }
    return 0;
}

static bool isMeshAutoDeforming(const MDagPath& path) {
    return classifyMeshMotion(path) != 0;
}

static inline uint64_t rtxHashMix64(uint64_t h, uint64_t v) {
    v ^= v >> 33;
    v *= 0xff51afd7ed558ccdULL;
    v ^= v >> 33;
    v *= 0xc4ceb9fe1a85ec53ULL;
    v ^= v >> 33;
    return h ^ v;
}

static uint64_t bucketDispHash(int bIdx) {
    if (bIdx < 0 || static_cast<size_t>(bIdx) >= gActiveBuckets.size() || !gActiveBuckets[bIdx]) return 0ull;
    const auto& p = gActiveBuckets[bIdx]->params;
    if (p.dispTexId < 0 || p.dispMode <= 0 || std::fabs(p.dispScale) <= 1e-7f) return 0ull;
    uint32_t scaleBits = 0u;
    std::memcpy(&scaleBits, &p.dispScale, sizeof(uint32_t));
    uint64_t h = rtxHashMix64(static_cast<uint64_t>(p.dispTexId + 1), (static_cast<uint64_t>(scaleBits) << 4) ^ static_cast<uint64_t>(p.dispMode));
    if (p.dispTexId >= reatoon_rtx::kUdimTexIdBase) {
        const size_t uidx = static_cast<size_t>(p.dispTexId - reatoon_rtx::kUdimTexIdBase);
        if (uidx < gUdimSlots.size()) {
            const auto& us = gUdimSlots[uidx];
            for (int32_t tid : us.tiles) {
                if (tid >= 0 && static_cast<size_t>(tid) < gTextures.size()) {
                    h = rtxHashMix64(h, static_cast<uint64_t>(gTextures[tid].revision));
                }
            }
        }
    } else if (static_cast<size_t>(p.dispTexId) < gTextures.size()) {
        h = rtxHashMix64(h, static_cast<uint64_t>(gTextures[p.dispTexId].revision));
    }
    return h;
}

// O(1) quick pose/bounds/topology fingerprint for unselected static meshes (no full-vertex scan!)
static uint64_t computeMeshQuickHash(const MDagPath& path) {
    MStatus st;
    MFnMesh fnMesh(path, &st);
    if (!st) return 0ull;
    uint32_t nPts = static_cast<uint32_t>(std::max(fnMesh.numVertices(&st), 0));
    uint32_t nPolys = static_cast<uint32_t>(std::max(fnMesh.numPolygons(&st), 0));
    uint64_t h = rtxHashMix64(static_cast<uint64_t>(nPts), static_cast<uint64_t>(nPolys));
    MMatrix wm = path.inclusiveMatrix(&st);
    if (st) {
        const double* m = &wm.matrix[0][0];
        for (int i = 0; i < 16; ++i) {
            float f = static_cast<float>(m[i]);
            if (f == 0.0f) f = 0.0f;
            uint32_t bits = 0;
            std::memcpy(&bits, &f, 4);
            h = rtxHashMix64(h, (static_cast<uint64_t>(bits) << 16) ^ static_cast<uint64_t>(i));
        }
    }
    MBoundingBox bb = fnMesh.boundingBox(&st);
    if (st) {
        MPoint mn = bb.min(), mx = bb.max();
        const float bvals[6] = {
            static_cast<float>(mn.x), static_cast<float>(mn.y), static_cast<float>(mn.z),
            static_cast<float>(mx.x), static_cast<float>(mx.y), static_cast<float>(mx.z)
        };
        for (int i = 0; i < 6; ++i) {
            float f = (bvals[i] == 0.0f) ? 0.0f : bvals[i];
            uint32_t bits = 0;
            std::memcpy(&bits, &f, 4);
            h = rtxHashMix64(h, (static_cast<uint64_t>(bits) << 24) ^ static_cast<uint64_t>(i + 32));
        }
    }
    const int smSig = readMeshSmoothSig(path.node());
    if (smSig != 0) {
        h = rtxHashMix64(h, static_cast<uint64_t>(smSig) * 0xbf58476d1ce4e5b9ULL);
    }
    {
        float dh = 1.0f, dz = 0.0f;
        int stype = 0, siters = 0;
        readMeshDispAttrs(path.node(), dh, dz, stype, siters);
        if (std::fabs(dh - 1.0f) > 1e-6f || std::fabs(dz) > 1e-6f || stype != 0 || siters != 0) {
            uint32_t hb = 0u, zb = 0u;
            std::memcpy(&hb, &dh, 4);
            std::memcpy(&zb, &dz, 4);
            h = rtxHashMix64(h, (static_cast<uint64_t>(hb) << 32) | static_cast<uint64_t>(zb));
            h = rtxHashMix64(h, (static_cast<uint64_t>(stype & 7) << 8) | static_cast<uint64_t>(siters & 15));
        }
    }
    return h;
}

// Fast deterministic 4-way unrolled + parallel raw-point hasher (~0.08ms for 450K verts vs ~3ms sequential!)
static uint64_t hashRawPointsFast(const float* rawPts, uint32_t nPts, uint64_t seed) {
    if (!rawPts || nPts == 0u) return seed;
    const size_t nFloats = static_cast<size_t>(nPts) * 3u;
    const size_t n64 = nFloats / 2u;
    const uint64_t* p64 = reinterpret_cast<const uint64_t*>(rawPts);
    auto hashSlice = [&](size_t s, size_t e, uint64_t init) -> uint64_t {
        uint64_t h0 = init;
        uint64_t h1 = init ^ 0x9e3779b97f4a7c15ULL;
        uint64_t h2 = init ^ 0xbf58476d1ce4e5b9ULL;
        uint64_t h3 = init ^ 0x94d049bb133111ebULL;
        size_t i = s;
        const size_t e4 = s + ((e - s) & ~size_t(3u));
        for (; i < e4; i += 4u) {
            h0 ^= p64[i + 0u] + 0x9e3779b97f4a7c15ULL + (h0 << 6) + (h0 >> 2);
            h1 ^= p64[i + 1u] + 0xbf58476d1ce4e5b9ULL + (h1 << 6) + (h1 >> 2);
            h2 ^= p64[i + 2u] + 0x94d049bb133111ebULL + (h2 << 6) + (h2 >> 2);
            h3 ^= p64[i + 3u] + 0x517cc1b727220a95ULL + (h3 << 6) + (h3 >> 2);
        }
        uint64_t vh = rtxHashMix64(rtxHashMix64(h0, h1), rtxHashMix64(h2, h3));
        for (; i < e; ++i) {
            vh ^= p64[i] + 0x9e3779b97f4a7c15ULL + (vh << 6) + (vh >> 2);
        }
        return vh;
    };
    uint64_t vh = seed;
    if (n64 >= 32768u) {
        constexpr uint32_t kChunks = 16u;
        uint64_t chunkHashes[kChunks] = {};
        const size_t step = (n64 + kChunks - 1u) / kChunks;
        gWorkerPool.parallelFor(kChunks, [&](uint32_t ci) {
            const size_t s = static_cast<size_t>(ci) * step;
            const size_t e = std::min(s + step, n64);
            chunkHashes[ci] = (s < e)
                ? hashSlice(s, e, 0xcbf29ce484222325ULL ^ (static_cast<uint64_t>(ci) * 0x9e3779b97f4a7c15ULL))
                : 0ull;
        });
        for (uint32_t ci = 0u; ci < kChunks; ++ci) {
            vh = rtxHashMix64(vh, chunkHashes[ci]);
        }
    } else {
        vh = hashSlice(0u, n64, seed);
    }
    if (nFloats & 1u) {
        uint32_t tail = 0;
        std::memcpy(&tail, rawPts + (nFloats - 1u), 4);
        vh ^= static_cast<uint64_t>(tail) + 0x9e3779b97f4a7c15ULL + (vh << 6) + (vh >> 2);
    }
    return vh;
}

// Exact full-mesh pose + deformation fingerprint: worldMatrix + ALL raw vertex positions + counts (~0.003ms / 10K verts)
static uint64_t computeMeshPoseHash(const MDagPath& path, uint32_t& outNPts, uint32_t& outNPolys, MMatrix* outWorldMat = nullptr) {
    outNPts = 0;
    outNPolys = 0;
    MStatus st;
    MFnMesh fnMesh(path, &st);
    if (!st) return 0ull;
    outNPts = static_cast<uint32_t>(std::max(fnMesh.numVertices(&st), 0));
    outNPolys = static_cast<uint32_t>(std::max(fnMesh.numPolygons(&st), 0));
    uint64_t h = rtxHashMix64(static_cast<uint64_t>(outNPts), static_cast<uint64_t>(outNPolys));

    MMatrix wm = path.inclusiveMatrix(&st);
    if (outWorldMat) *outWorldMat = st ? wm : MMatrix::identity;
    if (st) {
        const double* m = &wm.matrix[0][0];
        for (int i = 0; i < 16; ++i) {
            float f = static_cast<float>(m[i]);
            if (f == 0.0f) f = 0.0f;
            uint32_t bits = 0;
            std::memcpy(&bits, &f, 4);
            h = rtxHashMix64(h, (static_cast<uint64_t>(bits) << 16) ^ static_cast<uint64_t>(i));
        }
    }
    const float* rawPts = fnMesh.getRawPoints(&st);
    if (st && rawPts && outNPts > 0) {
        h = hashRawPointsFast(rawPts, outNPts, h);
    }
    const int smSig = readMeshSmoothSig(path.node());
    if (smSig != 0) {
        h = rtxHashMix64(h, static_cast<uint64_t>(smSig) * 0xbf58476d1ce4e5b9ULL);
    }
    {
        float dh = 1.0f, dz = 0.0f;
        int stype = 0, siters = 0;
        readMeshDispAttrs(path.node(), dh, dz, stype, siters);
        if (std::fabs(dh - 1.0f) > 1e-6f || std::fabs(dz) > 1e-6f || stype != 0 || siters != 0) {
            uint32_t hb = 0u, zb = 0u;
            std::memcpy(&hb, &dh, 4);
            std::memcpy(&zb, &dz, 4);
            h = rtxHashMix64(h, (static_cast<uint64_t>(hb) << 32) | static_cast<uint64_t>(zb));
            h = rtxHashMix64(h, (static_cast<uint64_t>(stype & 7) << 8) | static_cast<uint64_t>(siters & 15));
        }
    }
    return h;
}

static uint64_t hashUvArrays(const MFloatArray& ua, const MFloatArray& va, uint64_t seed) {
    const unsigned n = std::min(ua.length(), va.length());
    uint64_t h = seed ^ (static_cast<uint64_t>(n) * 0x9e3779b97f4a7c15ULL);
    if (n == 0u) return h;
    static std::vector<float> sU, sV;
    sU.resize(n);
    sV.resize(n);
    ua.get(sU.data());
    va.get(sV.data());
    const float* pu = sU.data();
    const float* pv = sV.data();
    for (unsigned i = 0; i < n; ++i) {
        uint32_t bu = 0, bv = 0;
        float fu = pu[i], fv = pv[i];
        if (fu == 0.0f) fu = 0.0f;
        if (fv == 0.0f) fv = 0.0f;
        std::memcpy(&bu, &fu, 4);
        std::memcpy(&bv, &fv, 4);
        uint64_t packed = (static_cast<uint64_t>(bu) << 32) | static_cast<uint64_t>(bv);
        h ^= packed + 0x9e3779b97f4a7c15ULL + (h << 6) + (h >> 2);
    }
    return h;
}

static uint64_t computeMeshUvHash(
    MFnMesh& fnMesh,
    const std::string& uvSet0,
    const std::string& uvSet1,
    MFloatArray* outU0 = nullptr,
    MFloatArray* outV0 = nullptr,
    MFloatArray* outU1 = nullptr,
    MFloatArray* outV1 = nullptr
) {
    MFloatArray localU0, localV0, localU1, localV1;
    MFloatArray& u0 = outU0 ? *outU0 : localU0;
    MFloatArray& v0 = outV0 ? *outV0 : localV0;
    MFloatArray& u1 = outU1 ? *outU1 : localU1;
    MFloatArray& v1 = outV1 ? *outV1 : localV1;
    u0.clear(); v0.clear(); u1.clear(); v1.clear();

    uint64_t h = 0x4f1bbcdcbfa54001ULL;
    MString sn0;
    const MString* p0 = nullptr;
    if (!uvSet0.empty()) { sn0 = uvSet0.c_str(); p0 = &sn0; }
    if (fnMesh.getUVs(u0, v0, p0) && u0.length() > 0) {
        h = hashUvArrays(u0, v0, h);
    }
    if (!uvSet1.empty()) {
        MString sn1(uvSet1.c_str());
        if (fnMesh.getUVs(u1, v1, &sn1) && u1.length() > 0) {
            h = hashUvArrays(u1, v1, h ^ 0x517cc1b727220a95ULL);
        }
    }
    return h;
}

// Multi-threaded in-place updater for a binding array (works for BOTH gRtxDynBindings and gRtxOverlayDynBindings!).
// - Main thread collects raw Maya pointers/arrays (zero Maya API calls on workers!)
// - Worker pool runs world-space transforms, orthonormal fast-path normals, and vertex/UV scatter in parallel!
// Returns: 0 = no change, 1 = updated cleanly (check outPosChanged vs outUvChanged!), -1 = topology changed (rebuild BLAS)
static double gDynSubVisMs = 0.0;
static double gDynSubNvMs = 0.0;
static double gDynSubPtsMs = 0.0;
static double gDynSubNormMs = 0.0;
static double gDynSubSmoothMs = 0.0;
static double gDynSubWorkMs = 0.0;
static uint32_t gDynSubSmCnt = 0u;
static uint32_t gDynSubRawNCnt = 0u;
static uint32_t gDynSubFbNCnt = 0u;

static void refreshRtxBoundDynFlags() {
    for (auto& kv : gActiveMeshMap) {
        kv.second.isRtxBoundDyn =
            (gRtxBaseDynKeys.count(kv.first) > 0) ||
            (gRtxOverlayDynKeys.count(kv.first) > 0) ||
            (gRtxRigidAnimKeys.count(kv.first) > 0);
    }
}

static int updateMeshBindingsCpu(
    std::vector<RtxDynMeshBinding>& bindings,
    std::vector<reatoon_rtx::RtxVertex>& verts,
    const std::unordered_set<unsigned long long>& selectedKeys,
    bool alwaysCheckUv,
    bool& outPosChanged,
    bool& outUvChanged,
    uint32_t& outDirtyStart,
    uint32_t& outDirtyCount,
    bool hasIsoFilter,
    const std::unordered_set<unsigned long long>* isoKeys,
    reatoon_rtx::RtxVertex* directStaging = nullptr
) {
    outPosChanged = false;
    outUvChanged = false;
    outDirtyStart = 0u;
    outDirtyCount = 0u;
    if (!alwaysCheckUv) {
        gDynSubVisMs = 0.0;
        gDynSubNvMs = 0.0;
        gDynSubPtsMs = 0.0;
        gDynSubNormMs = 0.0;
        gDynSubSmoothMs = 0.0;
        gDynSubWorkMs = 0.0;
        gDynSubSmCnt = 0u;
        gDynSubRawNCnt = 0u;
        gDynSubFbNCnt = 0u;
    }
    if (bindings.empty() || verts.empty()) return 0;

    struct MeshJob {
        RtxDynMeshBinding* bind = nullptr;
        bool posDirty = false;
        bool uvDirty = false;
        bool hideNaN = false;
        bool hasFullPoseHash = false;
        uint64_t nextPoseHash = 0;
        uint64_t nextQuickPoseHash = 0;
        uint64_t nextUvHash = 0;
        const float* rawPts = nullptr;
        uint32_t nPts = 0;
        float m00 = 1.0f, m01 = 0.0f, m02 = 0.0f;
        float m10 = 0.0f, m11 = 1.0f, m12 = 0.0f;
        float m20 = 0.0f, m21 = 0.0f, m22 = 1.0f;
        float tx = 0.0f, ty = 0.0f, tz = 0.0f;
        float n00 = 1.0f, n01 = 0.0f, n02 = 0.0f;
        float n10 = 0.0f, n11 = 1.0f, n12 = 0.0f;
        float n20 = 0.0f, n21 = 0.0f, n22 = 1.0f;
        bool isUnitRot = false;
        bool isIdentity = false;
        bool isOrthonormal = false;
        const float* rawNormsPtr = nullptr;
        bool useRawNormIds = false;
        std::vector<float> objNormsRaw;
        uint32_t nRawNorms = 0;
        std::vector<float> u0Raw, v0Raw, u1Raw, v1Raw;
        uint32_t nUv0 = 0, nUv1 = 0;
        bool isSmooth = false;
        bool smHasNorm = false;
        bool smHasUv0 = false;
        bool smHasUv1 = false;
        std::vector<float> smPos;
        std::vector<float> smNorm;
        std::vector<float> smUv0;
        std::vector<float> smUv1;
    };

    std::vector<MeshJob> jobs;
    jobs.reserve(bindings.size());

    uint32_t dirtyMin = UINT32_MAX;
    uint32_t dirtyMax = 0u;
    const unsigned frameMod4 = gFrameCounter & 3u;
    const bool playingNow = isPlaybackActive();
    uint32_t bIdx = 0u;

    // Phase A (Main thread): Maya API reads + O(1) strided playback pose fingerprinting
    for (auto& b : bindings) {
        const uint32_t myIdx = bIdx++;
        if (!b.dagPath.isValid()) return -1;
        // Handle live animated visibility toggling & Isolate Select on dynamic meshes in 0.02ms via finite zero-area hiding
        // (avoids triggering a full 4M-tri dynamic BLAS rebuild when a prop/FX mesh hides/shows mid-playback!).
        auto tV0 = std::chrono::steady_clock::now();
        bool visNow = b.dagPath.isVisible();
        if (visNow && hasIsoFilter && (!isoKeys || !isPathInIsoKeys(b.dagPath, *isoKeys))) {
            visNow = false;
        }
        if (visNow) {
            auto itM = gActiveMeshMap.find(b.key);
            if (itM != gActiveMeshMap.end() && itM->second.visPlugsCached) {
                for (const auto& ov : itM->second.ancestorOvrPlugs) {
                    if (!ov.en.isNull() && ov.en.asBool()) {
                        if ((!ov.vis.isNull() && !ov.vis.asBool()) ||
                            (!ov.shading.isNull() && !ov.shading.asBool()) ||
                            (!ov.dispType.isNull() && ov.dispType.asInt() == 1)) {
                            visNow = false;
                            break;
                        }
                    }
                }
            }
        }
        gDynSubVisMs += std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tV0).count();
        if (!visNow) {
            if (b.wasVisible) {
                b.wasVisible = false;
                b.hasQuickPoseHash = false;
                b.lastPoseHash = 0ull;
                MeshJob job;
                job.bind = &b;
                job.posDirty = true;
                job.hideNaN = true;
                outPosChanged = true;
                dirtyMin = std::min(dirtyMin, b.globalDynVertOffset);
                dirtyMax = std::max(dirtyMax, b.globalDynVertOffset + b.vertCount);
                jobs.push_back(std::move(job));
            }
            continue;
        }
        if (!b.wasVisible) {
            b.wasVisible = true;
            b.hasQuickPoseHash = false;
            b.lastPoseHash = 0ull;
        }
        auto tNv0 = std::chrono::steady_clock::now();
        MStatus st;
        MFnMesh fnMesh(b.dagPath, &st);
        if (!st) return -1;
        const bool isSel = (selectedKeys.count(b.key) > 0);
        // Smooth Mesh Preview (3-key) rarely toggles mid-playback -> skip 1000+ findPlug() lookups/frame during Play!
        int curSmSig = b.smoothSig;
        if (!playingNow || isSel || (((myIdx + gFrameCounter) & 15u) == 0u)) {
            curSmSig = readMeshSmoothSig(b.dagPath.node());
            if (curSmSig != b.smoothSig) return -1;
        }
        const uint32_t nPts = static_cast<uint32_t>(std::max(fnMesh.numVertices(&st), 0));
        const uint32_t nPolys = static_cast<uint32_t>(std::max(fnMesh.numPolygons(&st), 0));
        gDynSubNvMs += std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tNv0).count();
        if (!st || nPts != b.numPts || nPolys != b.numPolys || nPts == 0) return -1;
        if (b.globalDynVertOffset + b.vertCount > verts.size()) return -1;

        auto tPts0 = std::chrono::steady_clock::now();
        MMatrix worldMat = b.dagPath.inclusiveMatrix(&st);
        if (!st) worldMat.setToIdentity();
        const float* rawPts = fnMesh.getRawPoints(&st);
        gDynSubPtsMs += std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tPts0).count();
        if (!st || !rawPts) return -1;

        uint64_t baseHash = rtxHashMix64(static_cast<uint64_t>(nPts), static_cast<uint64_t>(nPolys));
        const double* wm = &worldMat.matrix[0][0];
        for (int i = 0; i < 16; ++i) {
            float f = static_cast<float>(wm[i]);
            if (f == 0.0f) f = 0.0f;
            uint32_t bits = 0;
            std::memcpy(&bits, &f, 4);
            baseHash = rtxHashMix64(baseHash, (static_cast<uint64_t>(bits) << 16) ^ static_cast<uint64_t>(i));
        }

        // Fast O(1) 64-vertex strided fingerprint: instantly flags moving meshes during playback
        // without scanning 400K+ vertex floats sequentially on the main thread!
        uint64_t quickHash = baseHash;
        {
            const uint32_t stride = (nPts > 64u) ? (nPts / 64u) : 1u;
            for (uint32_t vi = 0u; vi < nPts; vi += stride) {
                const float* p = rawPts + static_cast<size_t>(vi) * 3u;
                uint64_t xy = 0;
                uint32_t z = 0;
                std::memcpy(&xy, p, 8);
                std::memcpy(&z, p + 2, 4);
                quickHash ^= xy + 0x9e3779b97f4a7c15ULL + (quickHash << 6) + (quickHash >> 2);
                quickHash ^= static_cast<uint64_t>(z) + 0xbf58476d1ce4e5b9ULL + (quickHash << 6) + (quickHash >> 2);
            }
            if (nPts > 1u) {
                const float* pLast = rawPts + static_cast<size_t>(nPts - 1u) * 3u;
                uint64_t xy = 0;
                uint32_t z = 0;
                std::memcpy(&xy, pLast, 8);
                std::memcpy(&z, pLast + 2, 4);
                quickHash ^= xy + 0x94d049bb133111ebULL + (quickHash << 6) + (quickHash >> 2);
                quickHash ^= static_cast<uint64_t>(z) + 0x9e3779b97f4a7c15ULL + (quickHash << 6) + (quickHash >> 2);
            }
            if (curSmSig != 0) {
                quickHash = rtxHashMix64(quickHash, static_cast<uint64_t>(curSmSig) * 0xbf58476d1ce4e5b9ULL);
            }
        }

        bool posDirty = false;
        bool hasFullHash = false;
        uint64_t curHash = b.lastPoseHash;
        if (playingNow && !isSel) {
            if (!b.hasQuickPoseHash || quickHash != b.lastQuickPoseHash) {
                posDirty = true;
            } else if (((myIdx + gFrameCounter) & 7u) == 0u) {
                uint64_t vh = hashRawPointsFast(rawPts, nPts, baseHash);
                if (curSmSig != 0) {
                    vh = rtxHashMix64(vh, static_cast<uint64_t>(curSmSig) * 0xbf58476d1ce4e5b9ULL);
                }
                curHash = vh;
                hasFullHash = true;
                posDirty = (curHash != b.lastPoseHash);
            }
        } else {
            uint64_t vh = hashRawPointsFast(rawPts, nPts, baseHash);
            if (curSmSig != 0) {
                vh = rtxHashMix64(vh, static_cast<uint64_t>(curSmSig) * 0xbf58476d1ce4e5b9ULL);
            }
            curHash = vh;
            hasFullHash = true;
            posDirty = (curHash != b.lastPoseHash);
        }

        const bool hasUvTrack = (b.isSmoothMesh || b.isDisplacedSubdiv) ? !b.uvSet0.empty() : !b.cornerUvIds.empty();
        // Skip per-frame getUVs() Maya API calls on unselected meshes during playback/drag,
        // and throttle UV checks during active 3D vertex drags (UV Editor drags have posDirty==false -> instant!).
        const bool activePosDrag = posDirty && gInInteractionThisFrame;
        const bool checkUv = hasUvTrack && (
            alwaysCheckUv ||
            (isSel && (!activePosDrag || ((gFrameCounter & 7u) == 0u))) ||
            (!playingNow && !gInInteractionThisFrame && ((myIdx & 3u) == frameMod4))
        );
        MFloatArray u0, v0, u1, v1;
        uint64_t curUvHash = b.lastUvHash;
        bool uvDirty = false;
        if (checkUv) {
            curUvHash = computeMeshUvHash(fnMesh, b.uvSet0, b.uvSet1, &u0, &v0, &u1, &v1);
            uvDirty = (curUvHash != b.lastUvHash);
        }
        if (!posDirty && !uvDirty) {
            b.lastQuickPoseHash = quickHash;
            b.hasQuickPoseHash = true;
            continue;
        }
        // Subdivided displaced meshes have expanded topology (cornerVertIds cleared) ->
        // trigger clean re-extraction + re-subdivision + re-displacement on transform/mesh/UV edits.
        if (b.isDisplacedSubdiv) {
            return -1;
        }

        MeshJob job;
        job.bind = &b;
        job.posDirty = posDirty;
        job.uvDirty = uvDirty;
        job.hasFullPoseHash = hasFullHash;
        job.nextPoseHash = curHash;
        job.nextQuickPoseHash = quickHash;
        job.nextUvHash = curUvHash;
        job.rawPts = rawPts;
        job.nPts = nPts;
        job.isSmooth = b.isSmoothMesh;

        if (b.isSmoothMesh) {
            auto tSm0 = std::chrono::steady_clock::now();
            uint32_t smVerts = 0u;
            bool smOk = extractSmoothMeshVertsOnly(
                    b.dagPath, b.uvSet0, b.uvSet1, uvDirty,
                    job.smPos, job.smNorm, job.smUv0, job.smUv1,
                    smVerts, job.smHasNorm, job.smHasUv0, job.smHasUv1);
            gDynSubSmoothMs += std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tSm0).count();
            ++gDynSubSmCnt;
            if (!smOk || smVerts != b.vertCount) {
                return -1;
            }
            if (posDirty) {
                job.m00 = static_cast<float>(wm[0]); job.m01 = static_cast<float>(wm[1]); job.m02 = static_cast<float>(wm[2]);
                job.m10 = static_cast<float>(wm[4]); job.m11 = static_cast<float>(wm[5]); job.m12 = static_cast<float>(wm[6]);
                job.m20 = static_cast<float>(wm[8]); job.m21 = static_cast<float>(wm[9]); job.m22 = static_cast<float>(wm[10]);
                job.tx  = static_cast<float>(wm[12]); job.ty = static_cast<float>(wm[13]); job.tz = static_cast<float>(wm[14]);
                job.isUnitRot =
                    (std::fabs(job.m00 - 1.0f) < 1e-6f && std::fabs(job.m11 - 1.0f) < 1e-6f && std::fabs(job.m22 - 1.0f) < 1e-6f &&
                     std::fabs(job.m01) < 1e-6f && std::fabs(job.m02) < 1e-6f &&
                     std::fabs(job.m10) < 1e-6f && std::fabs(job.m12) < 1e-6f &&
                     std::fabs(job.m20) < 1e-6f && std::fabs(job.m21) < 1e-6f);
                job.isIdentity = job.isUnitRot && (std::fabs(job.tx) < 1e-6f && std::fabs(job.ty) < 1e-6f && std::fabs(job.tz) < 1e-6f);
                if (!job.isUnitRot) {
                    const float r0sq = job.m00 * job.m00 + job.m01 * job.m01 + job.m02 * job.m02;
                    const float r1sq = job.m10 * job.m10 + job.m11 * job.m11 + job.m12 * job.m12;
                    const float r2sq = job.m20 * job.m20 + job.m21 * job.m21 + job.m22 * job.m22;
                    const float d01  = job.m00 * job.m10 + job.m01 * job.m11 + job.m02 * job.m12;
                    const float d02  = job.m00 * job.m20 + job.m01 * job.m21 + job.m02 * job.m22;
                    const float d12  = job.m10 * job.m20 + job.m11 * job.m21 + job.m12 * job.m22;
                    job.isOrthonormal =
                        (std::fabs(r0sq - 1.0f) < 1e-4f && std::fabs(r1sq - 1.0f) < 1e-4f && std::fabs(r2sq - 1.0f) < 1e-4f &&
                         std::fabs(d01) < 1e-4f && std::fabs(d02) < 1e-4f && std::fabs(d12) < 1e-4f);
                    if (job.isOrthonormal) {
                        job.n00 = job.m00; job.n01 = job.m01; job.n02 = job.m02;
                        job.n10 = job.m10; job.n11 = job.m11; job.n12 = job.m12;
                        job.n20 = job.m20; job.n21 = job.m21; job.n22 = job.m22;
                    } else {
                        MMatrix normalMat = worldMat.inverse().transpose();
                        const double* nm = &normalMat.matrix[0][0];
                        job.n00 = static_cast<float>(nm[0]); job.n01 = static_cast<float>(nm[1]); job.n02 = static_cast<float>(nm[2]);
                        job.n10 = static_cast<float>(nm[4]); job.n11 = static_cast<float>(nm[5]); job.n12 = static_cast<float>(nm[6]);
                        job.n20 = static_cast<float>(nm[8]); job.n21 = static_cast<float>(nm[9]); job.n22 = static_cast<float>(nm[10]);
                    }
                }
                outPosChanged = true;
            }
            if (uvDirty) outUvChanged = true;
            dirtyMin = std::min(dirtyMin, b.globalDynVertOffset);
            dirtyMax = std::max(dirtyMax, b.globalDynVertOffset + b.vertCount);
            jobs.push_back(std::move(job));
            continue;
        }

        if (posDirty) {
            job.m00 = static_cast<float>(wm[0]); job.m01 = static_cast<float>(wm[1]); job.m02 = static_cast<float>(wm[2]);
            job.m10 = static_cast<float>(wm[4]); job.m11 = static_cast<float>(wm[5]); job.m12 = static_cast<float>(wm[6]);
            job.m20 = static_cast<float>(wm[8]); job.m21 = static_cast<float>(wm[9]); job.m22 = static_cast<float>(wm[10]);
            job.tx  = static_cast<float>(wm[12]); job.ty = static_cast<float>(wm[13]); job.tz = static_cast<float>(wm[14]);
            job.isUnitRot =
                (std::fabs(job.m00 - 1.0f) < 1e-6f && std::fabs(job.m11 - 1.0f) < 1e-6f && std::fabs(job.m22 - 1.0f) < 1e-6f &&
                 std::fabs(job.m01) < 1e-6f && std::fabs(job.m02) < 1e-6f &&
                 std::fabs(job.m10) < 1e-6f && std::fabs(job.m12) < 1e-6f &&
                 std::fabs(job.m20) < 1e-6f && std::fabs(job.m21) < 1e-6f);
            job.isIdentity = job.isUnitRot && (std::fabs(job.tx) < 1e-6f && std::fabs(job.ty) < 1e-6f && std::fabs(job.tz) < 1e-6f);
            if (!job.isUnitRot) {
                // Fast orthonormal rotation check (skips inverse().transpose() AND per-normal sqrt on rigid/orthonormal transforms!)
                const float r0sq = job.m00 * job.m00 + job.m01 * job.m01 + job.m02 * job.m02;
                const float r1sq = job.m10 * job.m10 + job.m11 * job.m11 + job.m12 * job.m12;
                const float r2sq = job.m20 * job.m20 + job.m21 * job.m21 + job.m22 * job.m22;
                const float d01  = job.m00 * job.m10 + job.m01 * job.m11 + job.m02 * job.m12;
                const float d02  = job.m00 * job.m20 + job.m01 * job.m21 + job.m02 * job.m22;
                const float d12  = job.m10 * job.m20 + job.m11 * job.m21 + job.m12 * job.m22;
                job.isOrthonormal =
                    (std::fabs(r0sq - 1.0f) < 1e-4f && std::fabs(r1sq - 1.0f) < 1e-4f && std::fabs(r2sq - 1.0f) < 1e-4f &&
                     std::fabs(d01) < 1e-4f && std::fabs(d02) < 1e-4f && std::fabs(d12) < 1e-4f);
                if (job.isOrthonormal) {
                    job.n00 = job.m00; job.n01 = job.m01; job.n02 = job.m02;
                    job.n10 = job.m10; job.n11 = job.m11; job.n12 = job.m12;
                    job.n20 = job.m20; job.n21 = job.m21; job.n22 = job.m22;
                } else {
                    MMatrix normalMat = worldMat.inverse().transpose();
                    const double* nm = &normalMat.matrix[0][0];
                    job.n00 = static_cast<float>(nm[0]); job.n01 = static_cast<float>(nm[1]); job.n02 = static_cast<float>(nm[2]);
                    job.n10 = static_cast<float>(nm[4]); job.n11 = static_cast<float>(nm[5]); job.n12 = static_cast<float>(nm[6]);
                    job.n20 = static_cast<float>(nm[8]); job.n21 = static_cast<float>(nm[9]); job.n22 = static_cast<float>(nm[10]);
                }
            }
            auto tN0 = std::chrono::steady_clock::now();
            if ((b.rawNormMode == 1u && b.rawNormCount > 0u && b.cornerRawNormIds.size() == b.vertCount) ||
                (b.rawNormMode == 2u && b.rawNormCount > 0u && b.cornerNormIds.size() == b.vertCount)) {
                MStatus rnSt;
                const int curNumNorms = fnMesh.numNormals(&rnSt);
                const float* rnPtr = (rnSt && curNumNorms >= static_cast<int>(b.rawNormCount)) ? fnMesh.getRawNormals(&rnSt) : nullptr;
                if (rnSt && rnPtr) {
                    job.rawNormsPtr = rnPtr;
                    job.nRawNorms = b.rawNormCount;
                    job.useRawNormIds = (b.rawNormMode == 1u);
                    ++gDynSubRawNCnt;
                }
            }
            if (!job.rawNormsPtr) {
                MFloatVectorArray objNorms;
                if (fnMesh.getNormals(objNorms, MSpace::kObject) && objNorms.length() > 0) {
                    job.nRawNorms = objNorms.length();
                    job.objNormsRaw.resize(static_cast<size_t>(job.nRawNorms) * 3u);
                    objNorms.get(reinterpret_cast<float(*)[3]>(job.objNormsRaw.data()));
                    job.rawNormsPtr = job.objNormsRaw.data();
                    ++gDynSubFbNCnt;
                }
            }
            gDynSubNormMs += std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tN0).count();
            outPosChanged = true;
        }
        if (uvDirty) {
            job.nUv0 = std::min(u0.length(), v0.length());
            if (job.nUv0 > 0u) {
                job.u0Raw.resize(job.nUv0);
                job.v0Raw.resize(job.nUv0);
                u0.get(job.u0Raw.data());
                v0.get(job.v0Raw.data());
            }
            if (!b.cornerUv1Ids.empty()) {
                job.nUv1 = std::min(u1.length(), v1.length());
                if (job.nUv1 > 0u) {
                    job.u1Raw.resize(job.nUv1);
                    job.v1Raw.resize(job.nUv1);
                    u1.get(job.u1Raw.data());
                    v1.get(job.v1Raw.data());
                }
            }
            outUvChanged = true;
        }

        dirtyMin = std::min(dirtyMin, b.globalDynVertOffset);
        dirtyMax = std::max(dirtyMax, b.globalDynVertOffset + b.vertCount);
        jobs.push_back(std::move(job));
    }

    if (jobs.empty()) return 0;

    auto processJobRange = [&](const MeshJob& job, uint32_t kStart, uint32_t kEnd, uint32_t& outChunkMin, uint32_t& outChunkMax) {
        const RtxDynMeshBinding& b = *job.bind;
        reatoon_rtx::RtxVertex* dst = verts.data() + b.globalDynVertOffset;
        outChunkMin = UINT32_MAX;
        outChunkMax = 0u;
        if (job.hideNaN) {
            // Collapse hidden dynamic mesh vertices to finite zero-area degenerate triangles at (0,0,0).
            // Unlike NaN inactive primitives (which are illegal to toggle during DXR 1.1 PERFORM_UPDATE),
            // finite zero-area triangles refit cleanly in both directions (visible <-> hidden) and never intersect any ray.
            for (uint32_t k = kStart; k < kEnd; ++k) {
                dst[k].pos[0] = 0.0f;
                dst[k].pos[1] = 0.0f;
                dst[k].pos[2] = 0.0f;
            }
            outChunkMin = b.globalDynVertOffset + kStart;
            outChunkMax = b.globalDynVertOffset + kEnd;
            if (directStaging) {
                std::memcpy(
                    directStaging + outChunkMin,
                    dst + kStart,
                    static_cast<size_t>(kEnd - kStart) * sizeof(reatoon_rtx::RtxVertex)
                );
            }
            return;
        }
        if (job.isSmooth) {
            if (job.posDirty) {
                const float* pPos = job.smPos.data();
                const float* pNorm = job.smHasNorm ? job.smNorm.data() : nullptr;
                const float m00 = job.m00, m01 = job.m01, m02 = job.m02;
                const float m10 = job.m10, m11 = job.m11, m12 = job.m12;
                const float m20 = job.m20, m21 = job.m21, m22 = job.m22;
                const float tx = job.tx, ty = job.ty, tz = job.tz;
                const float n00 = job.n00, n01 = job.n01, n02 = job.n02;
                const float n10 = job.n10, n11 = job.n11, n12 = job.n12;
                const float n20 = job.n20, n21 = job.n21, n22 = job.n22;
                const bool hasDispSc = (b.dispMode == 1 && b.dispScalar.size() == b.vertCount);
                const bool hasDispObjV = ((b.dispMode == 2 || b.dispMode == 3) && b.dispVec.size() == static_cast<size_t>(b.vertCount) * 3u);
                const bool hasDispWldV = (b.dispMode == 4 && b.dispVec.size() == static_cast<size_t>(b.vertCount) * 3u);
                const float* pDispSc = hasDispSc ? b.dispScalar.data() : nullptr;
                const float* pDispV = (hasDispObjV || hasDispWldV) ? b.dispVec.data() : nullptr;
                for (uint32_t k = kStart; k < kEnd; ++k) {
                    float px = pPos[k * 3 + 0], py = pPos[k * 3 + 1], pz = pPos[k * 3 + 2];
                    if (hasDispSc && pNorm) {
                        const float d = pDispSc[k];
                        px += pNorm[k * 3 + 0] * d;
                        py += pNorm[k * 3 + 1] * d;
                        pz += pNorm[k * 3 + 2] * d;
                    } else if (hasDispObjV) {
                        px += pDispV[k * 3 + 0];
                        py += pDispV[k * 3 + 1];
                        pz += pDispV[k * 3 + 2];
                    }
                    if (job.isIdentity) {
                        dst[k].pos[0] = px; dst[k].pos[1] = py; dst[k].pos[2] = pz;
                    } else if (job.isUnitRot) {
                        dst[k].pos[0] = px + tx; dst[k].pos[1] = py + ty; dst[k].pos[2] = pz + tz;
                    } else {
                        dst[k].pos[0] = px * m00 + py * m10 + pz * m20 + tx;
                        dst[k].pos[1] = px * m01 + py * m11 + pz * m21 + ty;
                        dst[k].pos[2] = px * m02 + py * m12 + pz * m22 + tz;
                    }
                    if (hasDispWldV) {
                        dst[k].pos[0] += pDispV[k * 3 + 0];
                        dst[k].pos[1] += pDispV[k * 3 + 1];
                        dst[k].pos[2] += pDispV[k * 3 + 2];
                    }
                    if (pNorm) {
                        const float sx = pNorm[k * 3 + 0], sy = pNorm[k * 3 + 1], sz = pNorm[k * 3 + 2];
                        if (job.isUnitRot) {
                            dst[k].setNormal(sx, sy, sz);
                        } else if (job.isOrthonormal) {
                            dst[k].setNormal(
                                sx * m00 + sy * m10 + sz * m20,
                                sx * m01 + sy * m11 + sz * m21,
                                sx * m02 + sy * m12 + sz * m22);
                        } else {
                            float rx = sx * n00 + sy * n10 + sz * n20;
                            float ry = sx * n01 + sy * n11 + sz * n21;
                            float rz = sx * n02 + sy * n12 + sz * n22;
                            float lenSq = rx * rx + ry * ry + rz * rz;
                            if (lenSq > 1e-16f) {
                                float inv = 1.0f / std::sqrt(lenSq);
                                rx *= inv; ry *= inv; rz *= inv;
                            } else {
                                rx = 0.0f; ry = 1.0f; rz = 0.0f;
                            }
                            dst[k].setNormal(rx, ry, rz);
                        }
                    }
                }
            }
            if (job.uvDirty && job.smHasUv0) {
                const float* pUv0 = job.smUv0.data();
                const float* pUv1 = job.smHasUv1 ? job.smUv1.data() : nullptr;
                for (uint32_t k = kStart; k < kEnd; ++k) {
                    const float u0 = pUv0[k * 2 + 0], v0 = pUv0[k * 2 + 1];
                    dst[k].uv[0] = u0; dst[k].uv[1] = v0;
                    dst[k].setUv1(pUv1 ? pUv1[k * 2 + 0] : u0, pUv1 ? pUv1[k * 2 + 1] : v0);
                }
            }
            outChunkMin = b.globalDynVertOffset + kStart;
            outChunkMax = b.globalDynVertOffset + kEnd;
            if (directStaging) {
                std::memcpy(
                    directStaging + outChunkMin,
                    dst + kStart,
                    static_cast<size_t>(kEnd - kStart) * sizeof(reatoon_rtx::RtxVertex)
                );
            }
            return;
        }
        uint32_t localMin = kEnd;
        uint32_t localMax = kStart;
        if (job.posDirty) {
            const uint32_t* cvIds = b.cornerVertIds.data();
            const int32_t* cnIds = job.useRawNormIds ? b.cornerRawNormIds.data() : b.cornerNormIds.data();
            const float* rawPts = job.rawPts;
            const float* rawNorms = job.rawNormsPtr;
            const uint32_t nRawNorms = job.nRawNorms;
            const bool hasNorms = (nRawNorms > 0u && rawNorms != nullptr);
            const bool hasDispSc = (b.dispMode == 1 && b.dispScalar.size() == b.vertCount);
            const bool hasDispObjV = ((b.dispMode == 2 || b.dispMode == 3) && b.dispVec.size() == static_cast<size_t>(b.vertCount) * 3u);
            const bool hasDispWldV = (b.dispMode == 4 && b.dispVec.size() == static_cast<size_t>(b.vertCount) * 3u);
            if (hasDispSc || hasDispObjV || hasDispWldV) {
                const float* pDispSc = hasDispSc ? b.dispScalar.data() : nullptr;
                const float* pDispV = (hasDispObjV || hasDispWldV) ? b.dispVec.data() : nullptr;
                const float m00 = job.m00, m01 = job.m01, m02 = job.m02;
                const float m10 = job.m10, m11 = job.m11, m12 = job.m12;
                const float m20 = job.m20, m21 = job.m21, m22 = job.m22;
                const float tx = job.tx, ty = job.ty, tz = job.tz;
                const float n00 = job.n00, n01 = job.n01, n02 = job.n02;
                const float n10 = job.n10, n11 = job.n11, n12 = job.n12;
                const float n20 = job.n20, n21 = job.n21, n22 = job.n22;
                for (uint32_t k = kStart; k < kEnd; ++k) {
                    const float* pp = rawPts + static_cast<size_t>(cvIds[k]) * 3u;
                    float x = pp[0], y = pp[1], z = pp[2];
                    uint32_t newOct = dst[k].octNormal;
                    const int32_t nid = cnIds[k];
                    const bool validN = (hasNorms && nid >= 0 && static_cast<uint32_t>(nid) < nRawNorms);
                    if (validN) {
                        const float* nv = rawNorms + static_cast<size_t>(nid) * 3u;
                        if (hasDispSc) {
                            const float d = pDispSc[k];
                            x += nv[0] * d; y += nv[1] * d; z += nv[2] * d;
                        }
                        if (job.isUnitRot) {
                            newOct = reatoon_rtx::packOctNormal(nv[0], nv[1], nv[2]);
                        } else if (job.isOrthonormal) {
                            newOct = reatoon_rtx::packOctNormal(
                                nv[0] * m00 + nv[1] * m10 + nv[2] * m20,
                                nv[0] * m01 + nv[1] * m11 + nv[2] * m21,
                                nv[0] * m02 + nv[1] * m12 + nv[2] * m22);
                        } else {
                            float rx = nv[0] * n00 + nv[1] * n10 + nv[2] * n20;
                            float ry = nv[0] * n01 + nv[1] * n11 + nv[2] * n21;
                            float rz = nv[0] * n02 + nv[1] * n12 + nv[2] * n22;
                            float lenSq = rx * rx + ry * ry + rz * rz;
                            if (lenSq > 1e-16f) { float inv = 1.0f / std::sqrt(lenSq); rx *= inv; ry *= inv; rz *= inv; }
                            else { rx = 0.0f; ry = 1.0f; rz = 0.0f; }
                            newOct = reatoon_rtx::packOctNormal(rx, ry, rz);
                        }
                    }
                    if (hasDispObjV) {
                        x += pDispV[k * 3 + 0]; y += pDispV[k * 3 + 1]; z += pDispV[k * 3 + 2];
                    }
                    float px = job.isIdentity ? x : (job.isUnitRot ? (x + tx) : (x * m00 + y * m10 + z * m20 + tx));
                    float py = job.isIdentity ? y : (job.isUnitRot ? (y + ty) : (x * m01 + y * m11 + z * m21 + ty));
                    float pz = job.isIdentity ? z : (job.isUnitRot ? (z + tz) : (x * m02 + y * m12 + z * m22 + tz));
                    if (hasDispWldV) {
                        px += pDispV[k * 3 + 0]; py += pDispV[k * 3 + 1]; pz += pDispV[k * 3 + 2];
                    }
                    if (px != dst[k].pos[0] || py != dst[k].pos[1] || pz != dst[k].pos[2] || newOct != dst[k].octNormal) {
                        dst[k].pos[0] = px; dst[k].pos[1] = py; dst[k].pos[2] = pz;
                        dst[k].octNormal = newOct;
                        if (k < localMin) localMin = k;
                        localMax = k + 1u;
                    }
                }
            } else if (job.isIdentity) {
                if (hasNorms) {
                    for (uint32_t k = kStart; k < kEnd; ++k) {
                        const float* pp = rawPts + static_cast<size_t>(cvIds[k]) * 3u;
                        const float px = pp[0], py = pp[1], pz = pp[2];
                        uint32_t newOct = dst[k].octNormal;
                        const int32_t nid = cnIds[k];
                        if (nid >= 0 && static_cast<uint32_t>(nid) < nRawNorms) {
                            const float* nv = rawNorms + static_cast<size_t>(nid) * 3u;
                            newOct = reatoon_rtx::packOctNormal(nv[0], nv[1], nv[2]);
                        }
                        if (px != dst[k].pos[0] || py != dst[k].pos[1] || pz != dst[k].pos[2] || newOct != dst[k].octNormal) {
                            dst[k].pos[0] = px; dst[k].pos[1] = py; dst[k].pos[2] = pz;
                            dst[k].octNormal = newOct;
                            if (k < localMin) localMin = k;
                            localMax = k + 1u;
                        }
                    }
                } else {
                    for (uint32_t k = kStart; k < kEnd; ++k) {
                        const float* pp = rawPts + static_cast<size_t>(cvIds[k]) * 3u;
                        const float px = pp[0], py = pp[1], pz = pp[2];
                        if (px != dst[k].pos[0] || py != dst[k].pos[1] || pz != dst[k].pos[2]) {
                            dst[k].pos[0] = px; dst[k].pos[1] = py; dst[k].pos[2] = pz;
                            if (k < localMin) localMin = k;
                            localMax = k + 1u;
                        }
                    }
                }
            } else if (job.isUnitRot) {
                const float tx = job.tx, ty = job.ty, tz = job.tz;
                if (hasNorms) {
                    for (uint32_t k = kStart; k < kEnd; ++k) {
                        const float* pp = rawPts + static_cast<size_t>(cvIds[k]) * 3u;
                        const float px = pp[0] + tx, py = pp[1] + ty, pz = pp[2] + tz;
                        uint32_t newOct = dst[k].octNormal;
                        const int32_t nid = cnIds[k];
                        if (nid >= 0 && static_cast<uint32_t>(nid) < nRawNorms) {
                            const float* nv = rawNorms + static_cast<size_t>(nid) * 3u;
                            newOct = reatoon_rtx::packOctNormal(nv[0], nv[1], nv[2]);
                        }
                        if (px != dst[k].pos[0] || py != dst[k].pos[1] || pz != dst[k].pos[2] || newOct != dst[k].octNormal) {
                            dst[k].pos[0] = px; dst[k].pos[1] = py; dst[k].pos[2] = pz;
                            dst[k].octNormal = newOct;
                            if (k < localMin) localMin = k;
                            localMax = k + 1u;
                        }
                    }
                } else {
                    for (uint32_t k = kStart; k < kEnd; ++k) {
                        const float* pp = rawPts + static_cast<size_t>(cvIds[k]) * 3u;
                        const float px = pp[0] + tx, py = pp[1] + ty, pz = pp[2] + tz;
                        if (px != dst[k].pos[0] || py != dst[k].pos[1] || pz != dst[k].pos[2]) {
                            dst[k].pos[0] = px; dst[k].pos[1] = py; dst[k].pos[2] = pz;
                            if (k < localMin) localMin = k;
                            localMax = k + 1u;
                        }
                    }
                }
            } else {
                const float m00 = job.m00, m01 = job.m01, m02 = job.m02;
                const float m10 = job.m10, m11 = job.m11, m12 = job.m12;
                const float m20 = job.m20, m21 = job.m21, m22 = job.m22;
                const float tx = job.tx, ty = job.ty, tz = job.tz;
                if (hasNorms && job.isOrthonormal) {
                    for (uint32_t k = kStart; k < kEnd; ++k) {
                        const float* pp = rawPts + static_cast<size_t>(cvIds[k]) * 3u;
                        const float x = pp[0], y = pp[1], z = pp[2];
                        const float px = x * m00 + y * m10 + z * m20 + tx;
                        const float py = x * m01 + y * m11 + z * m21 + ty;
                        const float pz = x * m02 + y * m12 + z * m22 + tz;
                        uint32_t newOct = dst[k].octNormal;
                        const int32_t nid = cnIds[k];
                        if (nid >= 0 && static_cast<uint32_t>(nid) < nRawNorms) {
                            const float* nv = rawNorms + static_cast<size_t>(nid) * 3u;
                            newOct = reatoon_rtx::packOctNormal(
                                nv[0] * m00 + nv[1] * m10 + nv[2] * m20,
                                nv[0] * m01 + nv[1] * m11 + nv[2] * m21,
                                nv[0] * m02 + nv[1] * m12 + nv[2] * m22);
                        }
                        if (px != dst[k].pos[0] || py != dst[k].pos[1] || pz != dst[k].pos[2] || newOct != dst[k].octNormal) {
                            dst[k].pos[0] = px; dst[k].pos[1] = py; dst[k].pos[2] = pz;
                            dst[k].octNormal = newOct;
                            if (k < localMin) localMin = k;
                            localMax = k + 1u;
                        }
                    }
                } else if (hasNorms) {
                    const float n00 = job.n00, n01 = job.n01, n02 = job.n02;
                    const float n10 = job.n10, n11 = job.n11, n12 = job.n12;
                    const float n20 = job.n20, n21 = job.n21, n22 = job.n22;
                    for (uint32_t k = kStart; k < kEnd; ++k) {
                        const float* pp = rawPts + static_cast<size_t>(cvIds[k]) * 3u;
                        const float x = pp[0], y = pp[1], z = pp[2];
                        const float px = x * m00 + y * m10 + z * m20 + tx;
                        const float py = x * m01 + y * m11 + z * m21 + ty;
                        const float pz = x * m02 + y * m12 + z * m22 + tz;
                        uint32_t newOct = dst[k].octNormal;
                        const int32_t nid = cnIds[k];
                        if (nid >= 0 && static_cast<uint32_t>(nid) < nRawNorms) {
                            const float* nv = rawNorms + static_cast<size_t>(nid) * 3u;
                            float rx = nv[0] * n00 + nv[1] * n10 + nv[2] * n20;
                            float ry = nv[0] * n01 + nv[1] * n11 + nv[2] * n21;
                            float rz = nv[0] * n02 + nv[1] * n12 + nv[2] * n22;
                            float lenSq = rx * rx + ry * ry + rz * rz;
                            if (lenSq > 1e-16f) {
                                float inv = 1.0f / std::sqrt(lenSq);
                                rx *= inv; ry *= inv; rz *= inv;
                            } else {
                                rx = 0.0f; ry = 1.0f; rz = 0.0f;
                            }
                            newOct = reatoon_rtx::packOctNormal(rx, ry, rz);
                        }
                        if (px != dst[k].pos[0] || py != dst[k].pos[1] || pz != dst[k].pos[2] || newOct != dst[k].octNormal) {
                            dst[k].pos[0] = px; dst[k].pos[1] = py; dst[k].pos[2] = pz;
                            dst[k].octNormal = newOct;
                            if (k < localMin) localMin = k;
                            localMax = k + 1u;
                        }
                    }
                } else {
                    for (uint32_t k = kStart; k < kEnd; ++k) {
                        const float* pp = rawPts + static_cast<size_t>(cvIds[k]) * 3u;
                        const float x = pp[0], y = pp[1], z = pp[2];
                        const float px = x * m00 + y * m10 + z * m20 + tx;
                        const float py = x * m01 + y * m11 + z * m21 + ty;
                        const float pz = x * m02 + y * m12 + z * m22 + tz;
                        if (px != dst[k].pos[0] || py != dst[k].pos[1] || pz != dst[k].pos[2]) {
                            dst[k].pos[0] = px; dst[k].pos[1] = py; dst[k].pos[2] = pz;
                            if (k < localMin) localMin = k;
                            localMax = k + 1u;
                        }
                    }
                }
            }
        }
        if (job.uvDirty && !b.cornerUvIds.empty()) {
            const int32_t* cu0 = b.cornerUvIds.data();
            const float* u0p = job.u0Raw.data();
            const float* v0p = job.v0Raw.data();
            const uint32_t nUv0 = job.nUv0;
            const bool hasUv1 = (!b.cornerUv1Ids.empty() && job.nUv1 > 0u);
            const int32_t* cu1 = hasUv1 ? b.cornerUv1Ids.data() : nullptr;
            const float* u1p = hasUv1 ? job.u1Raw.data() : nullptr;
            const float* v1p = hasUv1 ? job.v1Raw.data() : nullptr;
            const uint32_t nUv1 = job.nUv1;
            for (uint32_t k = kStart; k < kEnd; ++k) {
                const int32_t uid = cu0[k];
                float u = 0.0f, v = 0.0f;
                if (uid >= 0 && static_cast<uint32_t>(uid) < nUv0) {
                    u = u0p[uid];
                    v = v0p[uid];
                }
                uint32_t newUv1 = reatoon_rtx::packHalf2(u, v);
                if (hasUv1) {
                    const int32_t uid1 = cu1[k];
                    if (uid1 >= 0 && static_cast<uint32_t>(uid1) < nUv1) {
                        newUv1 = reatoon_rtx::packHalf2(u1p[uid1], v1p[uid1]);
                    }
                }
                if (u != dst[k].uv[0] || v != dst[k].uv[1] || newUv1 != dst[k].uv1Half2) {
                    dst[k].uv[0] = u;
                    dst[k].uv[1] = v;
                    dst[k].uv1Half2 = newUv1;
                    if (k < localMin) localMin = k;
                    localMax = k + 1u;
                }
            }
        }
        if (localMin < localMax) {
            outChunkMin = b.globalDynVertOffset + localMin;
            outChunkMax = b.globalDynVertOffset + localMax;
            if (directStaging) {
                std::memcpy(
                    directStaging + outChunkMin,
                    dst + localMin,
                    static_cast<size_t>(localMax - localMin) * sizeof(reatoon_rtx::RtxVertex)
                );
            }
        }
    };

    // Phase B (Worker Pool): build fine-grained vertex chunks across all changed meshes (~4K verts/chunk)
    struct WorkChunk {
        uint32_t jobIdx;
        uint32_t kStart;
        uint32_t kEnd;
    };
    std::vector<WorkChunk> chunks;
    chunks.reserve(jobs.size() * 4u);
    constexpr uint32_t kChunkVerts = 4096u;
    for (uint32_t ji = 0; ji < static_cast<uint32_t>(jobs.size()); ++ji) {
        const uint32_t vc = jobs[ji].bind->vertCount;
        for (uint32_t s = 0; s < vc; s += kChunkVerts) {
            chunks.push_back({ ji, s, std::min(s + kChunkVerts, vc) });
        }
    }
    std::vector<uint32_t> chunkMin(chunks.size(), UINT32_MAX);
    std::vector<uint32_t> chunkMax(chunks.size(), 0u);
    auto tWork0 = std::chrono::steady_clock::now();
    if (chunks.size() > 1u) {
        gWorkerPool.parallelFor(static_cast<uint32_t>(chunks.size()), [&](uint32_t ci) {
            const auto& c = chunks[ci];
            processJobRange(jobs[c.jobIdx], c.kStart, c.kEnd, chunkMin[ci], chunkMax[ci]);
        });
    } else if (!chunks.empty()) {
        const auto& c = chunks[0];
        processJobRange(jobs[c.jobIdx], c.kStart, c.kEnd, chunkMin[0], chunkMax[0]);
    }
    gDynSubWorkMs += std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tWork0).count();

    dirtyMin = UINT32_MAX;
    dirtyMax = 0u;
    for (size_t ci = 0; ci < chunks.size(); ++ci) {
        if (chunkMin[ci] < chunkMax[ci]) {
            dirtyMin = std::min(dirtyMin, chunkMin[ci]);
            dirtyMax = std::max(dirtyMax, chunkMax[ci]);
        }
    }

    for (auto& job : jobs) {
        if (job.posDirty) {
            if (job.hasFullPoseHash) job.bind->lastPoseHash = job.nextPoseHash;
            else job.bind->lastPoseHash ^= (job.nextQuickPoseHash ^ 0x9e3779b97f4a7c15ULL);
            job.bind->lastQuickPoseHash = job.nextQuickPoseHash;
            job.bind->hasQuickPoseHash = true;
        }
        if (job.uvDirty) job.bind->lastUvHash = job.nextUvHash;
    }
    if (dirtyMin < dirtyMax) {
        outDirtyStart = dirtyMin;
        outDirtyCount = dirtyMax - dirtyMin;
        return 1;
    }
    outPosChanged = false;
    outUvChanged = false;
    return 0;
}

// Convert Maya row-vector MMatrix (translation in row 3) to DXR 1.1 column-vector 3x4 Transform (translation in col 3)
static void mayaMatrixToDxr3x4(const MMatrix& m, float out[12]) {
    out[0]  = static_cast<float>(m(0, 0)); out[1]  = static_cast<float>(m(1, 0)); out[2]  = static_cast<float>(m(2, 0)); out[3]  = static_cast<float>(m(3, 0));
    out[4]  = static_cast<float>(m(0, 1)); out[5]  = static_cast<float>(m(1, 1)); out[6]  = static_cast<float>(m(2, 1)); out[7]  = static_cast<float>(m(3, 1));
    out[8]  = static_cast<float>(m(0, 2)); out[9]  = static_cast<float>(m(1, 2)); out[10] = static_cast<float>(m(2, 2)); out[11] = static_cast<float>(m(3, 2));
}

static uint64_t hashDxr3x4(uint64_t h, const float t[12]) {
    for (int i = 0; i < 12; ++i) {
        int32_t q = static_cast<int32_t>(std::llround(static_cast<double>(t[i]) * 1000.0));
        uint64_t v = static_cast<uint64_t>(static_cast<uint32_t>(q));
        h ^= v + 0x9e3779b97f4a7c15ULL + (h << 6) + (h >> 2);
    }
    return h;
}

static bool hasAnyVisibleInstancer() {
    if (gCachedInstRev == gBucketRevision && (isPlaybackActive() || (gFrameCounter - gCachedInstFrame) < 30u)) {
        return gCachedHasInstancers;
    }
    MStatus st;
    bool found = false;
    MItDag it(MItDag::kDepthFirst, MFn::kInstancer, &st);
    if (st) {
        for (; !it.isDone(); it.next()) {
            MDagPath dp;
            if (it.getPath(dp) && isDagPathShadedVisible(dp)) {
                found = true;
                break;
            }
        }
    }
    gCachedHasInstancers = found;
    gCachedInstRev = gBucketRevision;
    gCachedInstFrame = gFrameCounter;
    return found;
}

static bool isInstancerWorldMatSame(const RtxLiveInstancerBinding& li, double outMat[16]) {
    MStatus st;
    MMatrix wm = li.instancerPath.inclusiveMatrix(&st);
    if (!st) wm.setToIdentity();
    bool same = li.hasCache;
    for (int r = 0; r < 4; ++r) {
        for (int c = 0; c < 4; ++c) {
            double v = wm(r, c);
            outMat[r * 4 + c] = v;
            if (same && std::fabs(v - li.lastWorldMat[r * 4 + c]) > 1e-6) {
                same = false;
            }
        }
    }
    return same;
}

static bool allLiveInstancersConfirmedStatic() {
    if (gRtxLiveInstancers.empty()) return false;
    for (const auto& li : gRtxLiveInstancers) {
        if (!li.instancerPath.isValid() || !li.hasCache || !li.confirmedStatic || li.lastBucketRev != gBucketRevision) {
            return false;
        }
        double curWm[16] = {};
        if (!isInstancerWorldMatSame(li, curWm)) {
            return false;
        }
    }
    return true;
}

static void collectLiveInstances(
    std::vector<reatoon_rtx::RtxInstanceDesc>& outInsts,
    uint64_t& outHash,
    bool& outUnknownProto
) {
    outInsts.clear();
    outHash = 0x7a319c5e2b4d8f01ULL;
    outUnknownProto = false;

    for (auto& rm : gRtxLiveRigidMeshes) {
        if (!rm.dagPath.isValid()) { outUnknownProto = true; return; }
        bool v = rm.dagPath.isVisible();
        bool pv = true, cs = true;
        if (v && gFrameIsoActive && !isPathInIsoKeys(rm.dagPath, gFrameIsoKeys)) {
            v = false;
        }
        if (v) {
            if (rm.cachedEntryRev != gBucketRevision) {
                auto itM = gActiveMeshMap.find(rm.key);
                rm.cachedEntry = (itM != gActiveMeshMap.end()) ? &itM->second : nullptr;
                rm.cachedEntryRev = gBucketRevision;
                rm.pvCsResolved = false;
            }
            const MeshMaterialLookup* ent = rm.cachedEntry;
            if (ent && ent->visPlugsCached) {
                if (!ent->ancestorOvrPlugs.empty()) {
                    for (const auto& ov : ent->ancestorOvrPlugs) {
                        if (!ov.en.isNull() && ov.en.asBool()) {
                            if ((!ov.vis.isNull() && !ov.vis.asBool()) ||
                                (!ov.shading.isNull() && !ov.shading.asBool()) ||
                                (!ov.dispType.isNull() && ov.dispType.asInt() == 1)) {
                                v = false;
                                break;
                            }
                        }
                    }
                }
                if (v) {
                    if (!rm.pvCsResolved) {
                        rm.pvAnim = !ent->plugPv.isNull() && ent->plugPv.isDestination();
                        rm.csAnim = !ent->plugCs.isNull() && ent->plugCs.isDestination();
                        rm.cachedPv = ent->plugPv.isNull() ? true : ent->plugPv.asBool();
                        rm.cachedCs = ent->plugCs.isNull() ? true : ent->plugCs.asBool();
                        rm.pvCsResolved = true;
                    }
                    pv = rm.pvAnim ? ent->plugPv.asBool() : rm.cachedPv;
                    cs = rm.csAnim ? ent->plugCs.asBool() : rm.cachedCs;
                }
            } else {
                v = isDagPathShadedVisible(rm.dagPath, isDagPathVolumeMesh(rm.dagPath));
                if (v) {
                    if (!rm.pvCsResolved) {
                        MStatus pSt;
                        MFnDependencyNode fnR(rm.dagPath.node(), &pSt);
                        if (pSt) {
                            rm.cachedPv = readBoolPlug(fnR, "primaryVisibility", true);
                            rm.cachedCs = readBoolPlug(fnR, "castsShadows", true);
                        }
                        rm.pvCsResolved = true;
                    }
                    pv = rm.cachedPv;
                    cs = rm.cachedCs;
                }
            }
        }
        uint8_t mask = (v && (pv || cs)) ? static_cast<uint8_t>((pv ? 0x01u : 0u) | (cs ? 0x02u : 0u) | 0x04u) : 0x00u;
        reatoon_rtx::RtxInstanceDesc desc = {};
        desc.meshIdx = rm.instMeshIdx;
        desc.instanceMask = mask;
        desc.overrideMatIdx = rm.overrideMatIdx;
        if (mask != 0x00u) {
            MStatus st;
            MMatrix wm = rm.dagPath.inclusiveMatrix(&st);
            if (!st) wm.setToIdentity();
            mayaMatrixToDxr3x4(wm, desc.transform);
        }
        outHash = hashDxr3x4(outHash ^ (static_cast<uint64_t>(desc.meshIdx) * 0x94d049bb133111ebULL) ^ (static_cast<uint64_t>(mask) << 48), desc.transform);
        outInsts.push_back(desc);
    }

    for (const auto& lp : gRtxLiveProxies) {
        if (!lp.dagPath.isValid()) { outUnknownProto = true; return; }
        MStatus st;
        MMatrix wm = lp.dagPath.inclusiveMatrix(&st);
        if (!st) wm.setToIdentity();
        reatoon_rtx::RtxInstanceDesc desc = {};
        desc.meshIdx = lp.instMeshIdx;
        desc.instanceMask = lp.instanceMask;
        desc.overrideMatIdx = lp.overrideMatIdx;
        mayaMatrixToDxr3x4(wm, desc.transform);
        outHash = hashDxr3x4(outHash ^ (static_cast<uint64_t>(desc.meshIdx) * 0xbf58476d1ce4e5b9ULL), desc.transform);
        outInsts.push_back(desc);
    }

    for (const auto& ml : gRtxLiveMeshLights) {
        if (!ml.meshPath.isValid() || ml.lightSlotIdx < 0 || ml.lightSlotIdx >= gPbrLightCount || gPbrLights[ml.lightSlotIdx].type != 4) {
            outUnknownProto = true;
            return;
        }
        const auto& sl = gPbrLights[ml.lightSlotIdx];
        uint8_t mask = sl.meshLightVisible ? 0x05u : (!sl.meshLightShowOrig ? 0x04u : 0x00u);
        reatoon_rtx::RtxInstanceDesc desc = {};
        desc.meshIdx = ml.instMeshIdx;
        desc.instanceMask = mask;
        desc.overrideMatIdx = ml.matIdx;
        if (mask != 0x00u) {
            MStatus st;
            MMatrix wm = ml.meshPath.inclusiveMatrix(&st);
            if (!st) wm.setToIdentity();
            mayaMatrixToDxr3x4(wm, desc.transform);
        }
        outHash = hashDxr3x4(outHash ^ (static_cast<uint64_t>(desc.meshIdx) * 0x517cc1b727220a95ULL) ^ (static_cast<uint64_t>(mask) << 48), desc.transform);
        outInsts.push_back(desc);
    }

    const double curTimeVal = MAnimControl::currentTime().value();
    for (auto& li : gRtxLiveInstancers) {
        if (!li.instancerPath.isValid()) { outUnknownProto = true; return; }
        double curWm[16] = {};
        const bool wmSame = isInstancerWorldMatSame(li, curWm);
        if (li.hasCache && li.confirmedStatic && wmSame && li.lastBucketRev == gBucketRevision) {
            outHash ^= li.cachedHash;
            outInsts.insert(outInsts.end(), li.cachedDescs.begin(), li.cachedDescs.end());
            continue;
        }

        MStatus st;
        MFnInstancer fnInst(li.instancerPath, &st);
        if (!st) { outUnknownProto = true; return; }
        MDagPathArray allPaths;
        MMatrixArray allMats;
        MIntArray startIdx, pathIdx;
        MStatus instSt = fnInst.allInstances(allPaths, allMats, startIdx, pathIdx);
        if (!instSt) { outUnknownProto = true; return; }
        const int nMat = static_cast<int>(allMats.length());
        const int nStart = static_cast<int>(startIdx.length());
        const int nPathIdx = static_cast<int>(pathIdx.length());
        const int nPaths = static_cast<int>(allPaths.length());
        const int count = std::min(nMat, nStart);

        // Pre-resolve prototype DAG keys ONCE (O(nPaths) instead of O(8700+) string allocations!)
        std::vector<const std::vector<RtxProtoSubInstance>*> resolvedProtos(static_cast<size_t>(nPaths), nullptr);
        for (int pi = 0; pi < nPaths; ++pi) {
            unsigned long long pk = dagPathKey(allPaths[pi]);
            auto itP = li.protoMap.find(pk);
            if (itP != li.protoMap.end()) {
                resolvedProtos[static_cast<size_t>(pi)] = &itP->second;
            }
        }

        uint64_t liHash = 0x3f2a1d9e8c7b6a55ULL ^ (static_cast<uint64_t>(count) * 0x94d049bb133111ebULL);
        std::vector<reatoon_rtx::RtxInstanceDesc> curDescs;
        curDescs.reserve(static_cast<size_t>(std::max(count, 0)));
        for (int i = 0; i < count; ++i) {
            int s = startIdx[i];
            int e = (i + 1 < nStart) ? startIdx[i + 1] : nPathIdx;
            if (e > nPathIdx) e = nPathIdx;
            const MMatrix& instMat = allMats[i];
            for (int k = s; k < e; ++k) {
                int pi = pathIdx[k];
                if (pi < 0 || pi >= nPaths) continue;
                const auto* subs = resolvedProtos[static_cast<size_t>(pi)];
                if (!subs) {
                    outUnknownProto = true;
                    return;
                }
                for (const auto& sub : *subs) {
                    reatoon_rtx::RtxInstanceDesc desc = {};
                    desc.meshIdx = sub.instMeshIdx;
                    desc.instanceMask = li.instanceMask;
                    desc.overrideMatIdx = sub.overrideMatIdx;
                    MMatrix wm = sub.hasRelMat ? (sub.relMat * instMat) : instMat;
                    mayaMatrixToDxr3x4(wm, desc.transform);
                    liHash = hashDxr3x4(liHash ^ (static_cast<uint64_t>(desc.meshIdx) * 0x517cc1b727220a95ULL), desc.transform);
                    curDescs.push_back(desc);
                }
            }
        }

        // Auto-detect static MASH/particle instancers across distinct timeline frames:
        // If transforms are identical across 2 distinct frames, skip 100ms+ MFnInstancer::allInstances()!
        if (li.hasCache && wmSame && li.lastBucketRev == gBucketRevision && liHash == li.cachedHash) {
            if (std::fabs(curTimeVal - li.lastEvalTime) > 1e-4) {
                ++li.unchangedTimeFrames;
                if (li.unchangedTimeFrames >= 2u) {
                    li.confirmedStatic = true;
                }
            }
        } else {
            li.unchangedTimeFrames = 0u;
            li.confirmedStatic = false;
        }
        std::memcpy(li.lastWorldMat, curWm, sizeof(li.lastWorldMat));
        li.lastEvalTime = curTimeVal;
        li.lastBucketRev = gBucketRevision;
        li.cachedHash = liHash;
        li.cachedDescs = curDescs;
        li.hasCache = true;

        outHash ^= liHash;
        outInsts.insert(outInsts.end(), curDescs.begin(), curDescs.end());
    }
}

static void buildRtxMaterialsAndTextures(
    std::vector<reatoon_rtx::RtxMaterial>& outMaterials,
    std::vector<reatoon_rtx::RtxTextureUpload>& outTextures
) {
    outMaterials.clear();
    outMaterials.reserve(gActiveBuckets.size() + 32);
    gRtxActiveToonData.clear();
    gRtxActiveToonData.reserve(gActiveBuckets.size() + 32);
    std::vector<reatoon_rtx::RtxWorldProjLayer> allProjLayers;
    allProjLayers.reserve(64);
    for (size_t i = 0; i < gActiveBuckets.size(); ++i) {
        const auto& p = gActiveBuckets[i]->params;
        const bool isToonBucket = (p.toonMode != 2);
        reatoon_rtx::RtxMaterial m = {};
        m.baseColor[0] = p.baseColor[0]; m.baseColor[1] = p.baseColor[1]; m.baseColor[2] = p.baseColor[2];
        m.baseWeight = p.baseWeight;
        m.specColor[0] = p.specColor[0]; m.specColor[1] = p.specColor[1]; m.specColor[2] = p.specColor[2];
        m.specWeight = p.specWeight;
        m.specRoughness = p.specRoughness;
        m.specIOR = (p.pbrSpecIOR >= 1.0f) ? p.pbrSpecIOR : 1.5f;
        m.metalness = p.pbrMetalness;
        m.diffRoughness = p.pbrDiffuseRoughness;
        m.coatColor[0] = p.pbrCoatColor[0]; m.coatColor[1] = p.pbrCoatColor[1]; m.coatColor[2] = p.pbrCoatColor[2];
        m.coatWeight = p.pbrCoatWeight;
        m.coatRoughness = p.pbrCoatRoughness;
        m.coatIOR = (p.pbrCoatIOR >= 1.0f) ? p.pbrCoatIOR : 1.5f;
        m.sssWeight = p.pbrSubsurface;
        m.transmission = p.pbrTransmission;
        m.sssColor[0] = p.shadowColor[0]; m.sssColor[1] = p.shadowColor[1]; m.sssColor[2] = p.shadowColor[2];
        m.opacity = isToonBucket ? ((p.opacitySource == 2 && p.projTexId >= 0) ? 0.99f : 1.0f) : p.pbrScalarOpacity;
        m.emissionColor[0] = p.emissionColor[0]; m.emissionColor[1] = p.emissionColor[1]; m.emissionColor[2] = p.emissionColor[2];
        m.emissionWeight = p.emissionWeight;
        m.baseTexIdx = p.baseTexId;
        m.pbrTexIdx = (p.toonMode == 2) ? p.pbrMapsTexId : -1;
        m.opacityTexIdx = (isToonBucket && p.opacitySource != 1) ? -1 : p.opacityTexId;
        m.normalTexIdx = p.normalTexId;
        m.emissionTexIdx = p.highlightTexId;
        m.flags = (p.pbrAlphaCutout ? 1u : 0u) | (p.toonMode == 2 ? 2u : 0u) | (p.normalTexId >= 0 ? 4u : 0u)
                | (p.rtxBaseUvSet != 0 ? 16u : 0u) | (p.rtxDetailUvSet != 0 ? 32u : 0u)
                | (p.pbrThinWalled ? 64u : 0u) | (p.pbrIsVolume ? 128u : 0u)
                | ((isToonBucket && gRtxHandlesAiToon) ? 256u : 0u);
        if (!p.pbrIsVolume && p.baseWeight <= 1e-4f && p.specWeight <= 1e-4f && p.pbrMetalness <= 1e-4f && p.pbrTransmission <= 1e-4f && p.pbrSubsurface <= 1e-4f && p.emissionWeight > 0.0f) {
            m.flags |= 8u;
        }
        m.normalStrength = p.normalStrength;
        m.detailTexIdx = p.rtxDetailTexId;
        m.detailBlendMode = static_cast<uint32_t>(std::max(p.rtxDetailBlendMode, 0));
        m.detailAlpha = p.rtxDetailAlpha;
        m.transExtraRough = p.pbrTransExtraRough;
        m.transDepth = p.pbrTransDepth;
        m.transColor[0] = p.pbrTransColor[0]; m.transColor[1] = p.pbrTransColor[1]; m.transColor[2] = p.pbrTransColor[2];
        m.transScatterAniso = p.pbrTransScatterAniso;
        m.transScatter[0] = p.pbrTransScatter[0]; m.transScatter[1] = p.pbrTransScatter[1]; m.transScatter[2] = p.pbrTransScatter[2];
        m.sssScale = p.pbrSssScale;
        m.sssRadius[0] = p.pbrSssRadius[0]; m.sssRadius[1] = p.pbrSssRadius[1]; m.sssRadius[2] = p.pbrSssRadius[2];
        m.sssAniso = p.pbrSssAniso;
        m.sssTexIdx = (p.toonMode == 2) ? p.shadowTexId : -1;
        m.transTexIdx = (p.toonMode == 2) ? p.pbrTransTexId : -1;
        m.sssType = static_cast<uint32_t>(std::max(p.pbrSssType, 0));
        m.coatTexIdx = (p.toonMode == 2) ? p.pbrCoatTexId : -1;
        m.projLayerStart = 0u;
        m.projLayerCount = 0u;
        m.transProjLayer = -1;
        m.thinFilmThickness = std::max(0.0f, p.pbrThinFilmThickness);
        m.thinFilmIOR = (p.pbrThinFilmIOR >= 1.0f) ? p.pbrThinFilmIOR : 1.5f;
        m.transDispersion = std::max(0.0f, p.pbrTransDispersion);
        m.pad2 = 0.0f;
        m.pad3 = 0.0f;
        if (p.toonMode == 2 && !p.rtxProjLayers.empty()) {
            uint32_t startIdx = static_cast<uint32_t>(allProjLayers.size());
            uint32_t avail = (startIdx < 512u) ? (512u - startIdx) : 0u;
            uint32_t cnt = std::min(static_cast<uint32_t>(p.rtxProjLayers.size()), avail);
            if (cnt > 0u) {
                m.projLayerStart = startIdx;
                m.projLayerCount = cnt;
                for (uint32_t k = 0; k < cnt; ++k) {
                    allProjLayers.push_back(p.rtxProjLayers[k]);
                }
                if (p.pbrTransProjLocalIdx >= 0 && static_cast<uint32_t>(p.pbrTransProjLocalIdx) < cnt) {
                    m.transProjLayer = static_cast<int32_t>(startIdx + static_cast<uint32_t>(p.pbrTransProjLocalIdx));
                }
            }
        }
        m.pad2 = 0.0f;
        outMaterials.push_back(m);

        reatoon_rtx::RtxToonData td = {};
        td.toonMode = p.toonMode;
        td.shadowInvert = p.shadowInvert;
        td.highlightSource = p.highlightSource;
        td.opacitySource = p.opacitySource;
        td.projTarget = p.projTarget;
        td.clampOutput = p.clampOutput;
        td.isTransparent = p.isTransparent ? 1 : 0;
        td.shadowTexIdx = p.shadowTexId;
        td.baseRampTexIdx = p.baseRampTexId;
        td.specRampTexIdx = p.specRampTexId;
        td.shadowFacingTexIdx = p.shadowFacingTexId;
        td.highlightFacingTexIdx = p.highlightFacingTexId;
        td.highlightTexIdx = p.highlightTexId;
        td.projTexIdx = p.projTexId;
        td.shadowMix = p.shadowMix;
        td.indirectDiffuse = p.indirectDiffuse;
        td.shadowColor[0] = p.shadowColor[0]; td.shadowColor[1] = p.shadowColor[1]; td.shadowColor[2] = p.shadowColor[2];
        td.specAnisotropy = p.specAnisotropy;
        td.specRotation = p.specRotation;
        td.highlightMix = p.highlightMix;
        td.rimWeight = p.rimWeight;
        td.rimWidth = p.rimWidth;
        td.rimColor[0] = p.rimColor[0]; td.rimColor[1] = p.rimColor[1]; td.rimColor[2] = p.rimColor[2];
        td.rimTint = p.rimTint;
        for (int r = 0; r < 4; ++r) {
            for (int c = 0; c < 4; ++c) {
                td.projMatrix[r * 4 + c] = static_cast<float>(p.projMatrix(r, c));
            }
        }
        gRtxActiveToonData.push_back(td);
    }
    if (!allProjLayers.empty()) {
        gRtxAsync.waitIdle();
        gRtxEngine.uploadProjLayers(allProjLayers.data(), static_cast<uint32_t>(allProjLayers.size()));
    }
    if (!gRtxActiveToonData.empty()) {
        gRtxAsync.waitIdle();
        gRtxEngine.uploadToonData(gRtxActiveToonData.data(), static_cast<uint32_t>(gRtxActiveToonData.size()));
    }
    {
        std::vector<reatoon_rtx::RtxUdimSet> udimSets;
        std::vector<int32_t> udimTileMap;
        udimSets.reserve(gUdimSlots.size());
        for (size_t ui = 0; ui < gUdimSlots.size() && ui < reatoon_rtx::kMaxUdimSets; ++ui) {
            const auto& slot = gUdimSlots[ui];
            reatoon_rtx::RtxUdimSet s = {};
            s.minU = slot.minU;
            s.minV = slot.minV;
            s.cols = slot.cols;
            s.rows = slot.rows;
            s.fallbackTexIdx = slot.fallbackTexId;
            s.flags = 0u;
            s.pad = 0u;
            const size_t need = (slot.cols > 0 && slot.rows > 0)
                ? static_cast<size_t>(slot.cols) * static_cast<size_t>(slot.rows)
                : 0u;
            if (need > 0u && udimTileMap.size() + need <= reatoon_rtx::kMaxUdimTileEntries) {
                s.tableOffset = static_cast<uint32_t>(udimTileMap.size());
                for (size_t k = 0; k < need; ++k) {
                    int32_t tid = (k < slot.tiles.size()) ? slot.tiles[k] : -1;
                    udimTileMap.push_back(tid);
                }
            } else {
                s.cols = 0;
                s.rows = 0;
                s.tableOffset = 0u;
            }
            udimSets.push_back(s);
        }
        gRtxAsync.waitIdle();
        gRtxEngine.uploadUdimTables(
            udimSets.empty() ? nullptr : udimSets.data(),
            static_cast<uint32_t>(udimSets.size()),
            udimTileMap.empty() ? nullptr : udimTileMap.data(),
            static_cast<uint32_t>(udimTileMap.size())
        );
    }

    outTextures.assign(gTextures.size(), reatoon_rtx::RtxTextureUpload{});
    for (size_t i = 0; i < gTextures.size(); ++i) {
        const auto& slot = gTextures[i];
        auto& tu = outTextures[i];
        tu.width = static_cast<int>(slot.width);
        tu.height = static_cast<int>(slot.height);
        tu.revision = (static_cast<uint64_t>(slot.revision) << 32)
                    ^ (static_cast<uint64_t>(slot.width) << 16)
                    ^ static_cast<uint64_t>(slot.height)
                    ^ (slot.isMaskR8 ? 0x1000000000000000ULL : 0x2000000000000000ULL);
        if (!slot.rtxRgba16f.empty()) {
            tu.isFloat = true;
            tu.rgba16f = slot.rtxRgba16f.data();
        } else if (!slot.rtxRgba8.empty()) {
            tu.isFloat = false;
            tu.rgba8 = slot.rtxRgba8.data();
        }
    }
}

static void appendLiveMeshLightMaterials(std::vector<reatoon_rtx::RtxMaterial>& mats) {
    for (const auto& lml : gRtxLiveMeshLights) {
        if (lml.matIdx < 0) continue;
        if (static_cast<size_t>(lml.matIdx) >= mats.size()) {
            mats.resize(static_cast<size_t>(lml.matIdx) + 1u);
        }
        reatoon_rtx::RtxMaterial mlMat = {};
        mlMat.opacity = 1.0f;
        mlMat.flags = 2u | 8u | 512u; // arnoldOwned | isUnlitEmission | isMeshLightSurface
        mlMat.baseTexIdx = mlMat.pbrTexIdx = mlMat.opacityTexIdx = mlMat.normalTexIdx = mlMat.emissionTexIdx = -1;
        mlMat.detailTexIdx = mlMat.sssTexIdx = mlMat.transTexIdx = mlMat.coatTexIdx = mlMat.transProjLayer = -1;
        mlMat.pad2 = static_cast<float>(lml.lightSlotIdx);
        mats[static_cast<size_t>(lml.matIdx)] = mlMat;
    }
}

static bool ensureRtxEngineInitialized() {
    waitRtxPreinit();
    if (!gRtxInitTried) {
        gRtxInitTried = true;
        std::string shaderDir = gShaderPath;
        size_t pos = shaderDir.find_last_of("\\/");
        if (pos != std::string::npos) shaderDir = shaderDir.substr(0, pos);
        if (!gRtxEngine.initialize(shaderDir)) {
            gLastError = "RTX init failed: " + gRtxEngine.lastError();
            return false;
        }
    }
    return gRtxEngine.isAvailable();
}

static int fullViewportFgMultiplierLimit() {
    if (gRtxUpscaler == 1u) {
        if (!gRtxCamBasisValid || gRtxCamIsOrtho) return 1;
        gRtxAsync.waitIdle();
        return gRtxEngine.isFsrFgAvailable() ? 2 : 1;
    }
    if (gRtxUpscaler == 0u && gRtxEngine.isDlssFgAvailable()) return gRtxEngine.dlssFgMaxMultiplier();
    return 1;
}

static bool syncRtxSceneFromMaya(
    const MString& destination,
    bool frameIsoActive,
    const std::unordered_set<unsigned long long>& frameIsoKeys
) {
    auto tStart = std::chrono::steady_clock::now();
    if (!ensureRtxEngineInitialized()) return false;
    auto tInit = std::chrono::steady_clock::now();

    if (gRtxSkyDirty && gRtxSkyW > 0 && gRtxSkyH > 0 && !gRtxSkyRgba.empty()) {
        gRtxAsync.waitIdle();
        gRtxEngine.uploadSkyEnv(gRtxSkyW, gRtxSkyH, gRtxSkyRgba.data());
        gRtxSkyDirty = false;
    }
    auto tSky = std::chrono::steady_clock::now();

    // Use the exact Isolate Select state resolved in PreviewToonOverride::setup() so RTX and VP2
    // always stay 100% synchronized even during offscreen playblast or when Hypershade is open.
    const bool hasIsoFilter = frameIsoActive;
    const std::unordered_set<unsigned long long>& isoKeys = frameIsoKeys;

    // Fast (<0.1ms) per-frame visibility + Display Layer + Isolate Select + Render Layer signature hash
    auto hashMix = [](uint64_t h, uint64_t v) -> uint64_t {
        v ^= v >> 33;
        v *= 0xff51afd7ed558ccdULL;
        v ^= v >> 33;
        v *= 0xc4ceb9fe1a85ec53ULL;
        v ^= v >> 33;
        return h ^ v;
    };
    auto readVisFlags = [&](const MDagPath& path, bool& outVis, bool& outPv, bool& outCs) {
        outVis = isDagPathShadedVisible(path, isDagPathVolumeMesh(path)) && (!hasIsoFilter || isPathInIsoKeys(path, isoKeys));
        if (!outVis) { outPv = false; outCs = false; return; }
        MStatus st;
        MFnDependencyNode fn(path.node(), &st);
        outPv = st ? readBoolPlug(fn, "primaryVisibility", true) : true;
        outCs = st ? readBoolPlug(fn, "castsShadows", true) : true;
    };
    auto readVisFlagsCached = [&](MeshMaterialLookup& entry, bool& outVis, bool& outPv, bool& outCs) {
        const MDagPath& path = entry.dagPath;
        if (!path.isValid() || !path.isVisible()) {
            outVis = outPv = outCs = false;
            entry.cachedVis = entry.cachedPv = entry.cachedCs = false;
            return;
        }
        if (hasIsoFilter && !isPathInIsoKeys(path, isoKeys)) {
            outVis = outPv = outCs = false;
            entry.cachedVis = entry.cachedPv = entry.cachedCs = false;
            return;
        }
        if (!entry.visPlugsCached) {
            MStatus st;
            MFnDependencyNode fn(path.node(), &st);
            if (st) {
                MPlug pPv = fn.findPlug("primaryVisibility", true, &st);
                if (st) entry.plugPv = pPv;
                MPlug pCs = fn.findPlug("castsShadows", true, &st);
                if (st) entry.plugCs = pCs;
                MPlug pSm = fn.findPlug("displaySmoothMesh", true, &st);
                if (st) entry.plugDispSmooth = pSm;
                MPlug pSl = fn.findPlug("smoothLevel", true, &st);
                if (st) entry.plugSmoothLvl = pSl;
            }
            entry.ancestorOvrPlugs.clear();
            entry.hasAnimVis = false;
            MDagPath cur = path;
            while (cur.length() > 0) {
                MFnDependencyNode fnC(cur.node(), &st);
                if (st) {
                    MStatus sVisNode;
                    MPlug pNodeVis = fnC.findPlug("visibility", true, &sVisNode);
                    if (sVisNode && pNodeVis.isDestination()) {
                        entry.hasAnimVis = true;
                    }
                    MStatus sEn;
                    MPlug pOvr = fnC.findPlug("overrideEnabled", true, &sEn);
                    if (sEn) {
                        const bool ovrDest = pOvr.isDestination();
                        if (ovrDest) entry.hasAnimVis = true;
                        if (ovrDest || pOvr.asBool()) {
                            MeshMaterialLookup::AncestorOvrPlugs ov;
                            ov.en = pOvr;
                            MStatus s1, s2, s3;
                            MPlug pVis = fnC.findPlug("overrideVisibility", true, &s1);
                            if (s1) {
                                if (pVis.isDestination()) entry.hasAnimVis = true;
                                ov.vis = pVis;
                            }
                            MPlug pShd = fnC.findPlug("overrideShading", true, &s2);
                            if (s2) ov.shading = pShd;
                            MPlug pDt = fnC.findPlug("overrideDisplayType", true, &s3);
                            if (s3) ov.dispType = pDt;
                            entry.ancestorOvrPlugs.push_back(std::move(ov));
                        }
                    }
                }
                if (!cur.pop()) break;
            }
            entry.visPlugsCached = true;
        }
        const bool entryIsVol = isEntryVolumeMesh(entry);
        for (const auto& ov : entry.ancestorOvrPlugs) {
            if (!ov.en.isNull() && ov.en.asBool()) {
                if (!ov.vis.isNull() && !ov.vis.asBool()) {
                    outVis = outPv = outCs = false;
                    entry.cachedVis = entry.cachedPv = entry.cachedCs = false;
                    return;
                }
                if (!entryIsVol && !ov.shading.isNull() && !ov.shading.asBool()) {
                    outVis = outPv = outCs = false;
                    entry.cachedVis = entry.cachedPv = entry.cachedCs = false;
                    return;
                }
                if (!entryIsVol && !ov.dispType.isNull() && ov.dispType.asInt() == 1) {
                    outVis = outPv = outCs = false;
                    entry.cachedVis = entry.cachedPv = entry.cachedCs = false;
                    return;
                }
            }
        }
        outVis = true;
        outPv = entry.plugPv.isNull() ? true : entry.plugPv.asBool();
        outCs = entry.plugCs.isNull() ? true : entry.plugCs.asBool();
        entry.cachedVis = true;
        entry.cachedPv = outPv;
        entry.cachedCs = outCs;
    };

    auto readSmoothSigFast = [](const MeshMaterialLookup& entry) -> int {
        if (!gRtxSmoothMeshEnabled || entry.plugDispSmooth.isNull()) return 0;
        int mode = entry.plugDispSmooth.asInt();
        if (mode == 0) return 0;
        int lvl = entry.plugSmoothLvl.isNull() ? 2 : std::clamp(entry.plugSmoothLvl.asInt(), 0, 6);
        return (mode & 3) | (lvl << 2);
    };

    auto tVisStart = std::chrono::steady_clock::now();
    const double curTimeNow = MAnimControl::currentTime().value();
    const bool playingNow = isPlaybackActive();
    const bool timeChangedNow = (curTimeNow != gLastRtxSyncTime);
    const bool cleanThrottleEligible =
        gRtxUploadedHasAnyMesh &&
        (gRtxUploadedRev == gBucketRevision) &&
        (gRtxUploadedProxyRev == gRtxProxyRevision) &&
        (gRtxUploadedGeomGen == gSceneGeomGeneration) &&
        (gRtxUploadedMatRev == gMaterialRevision) &&
        !hasIsoFilter &&
        !gRtxUploadedHasIso;

    // Zero-scan fast path (<0.05ms) for pure camera orbit / static idle refine:
    // When timeline time, scene revisions, materials, and Isolate Select are unchanged and nothing is selected,
    // skip all 8,500+ mesh visHash / staticHash / dynamic binding CPU loops!
    uint64_t curSelHash = 0ull;
    {
        MSelectionList selFast;
        if (MGlobal::getActiveSelectionList(selFast) && selFast.length() > 0) {
            const unsigned lim = std::min<unsigned>(selFast.length(), 32u);
            for (unsigned si = 0; si < lim; ++si) {
                MDagPath sp;
                if (!selFast.getDagPath(si, sp) || !sp.isValid()) continue;
                // Ignore pure camera/light/locator/curve/joint selections on stationary orbit frames!
                if (sp.node().hasFn(MFn::kCamera) || sp.node().hasFn(MFn::kLight) ||
                    sp.node().hasFn(MFn::kLocator) || sp.node().hasFn(MFn::kNurbsCurve)) {
                    continue;
                }
                if (sp.node().hasFn(MFn::kTransform)) {
                    MDagPath sh = sp;
                    if (sh.extendToShape() && (sh.node().hasFn(MFn::kCamera) || sh.node().hasFn(MFn::kLight) ||
                        sh.node().hasFn(MFn::kLocator) || sh.node().hasFn(MFn::kNurbsCurve))) {
                        continue;
                    }
                }
                if (curSelHash == 0ull) curSelHash = 0x517cc1b727220a95ULL ^ static_cast<uint64_t>(selFast.length());
                curSelHash = hashMix(curSelHash, dagPathKey(sp));
            }
        }
    }
    uint64_t curMeshLightLiveSig = 14695981039346656037ULL;
    for (int mli = 0; mli < gPbrLightCount; ++mli) {
        const auto& sl = gPbrLights[mli];
        if (sl.type != 4 || !sl.meshLightMeshPath.isValid()) continue;
        unsigned long long mk = dagPathKey(sl.meshLightMeshPath);
        uint64_t flagsBits = (sl.meshLightVisible ? 1ULL : 0ULL) | (sl.meshLightShowOrig ? 2ULL : 0ULL);
        int32_t qx = static_cast<int32_t>(std::llround(static_cast<double>(sl.posType[0]) * 100.0));
        int32_t qy = static_cast<int32_t>(std::llround(static_cast<double>(sl.posType[1]) * 100.0));
        int32_t qz = static_cast<int32_t>(std::llround(static_cast<double>(sl.posType[2]) * 100.0));
        int32_t qr = static_cast<int32_t>(std::llround(static_cast<double>(sl.meshLightRadius) * 100.0));
        curMeshLightLiveSig = hashMix(curMeshLightLiveSig, (mk * 1099511628211ULL) ^ (static_cast<uint64_t>(mli) << 40) ^ (flagsBits << 32));
        curMeshLightLiveSig = hashMix(curMeshLightLiveSig, (static_cast<uint64_t>(static_cast<uint32_t>(qx)) << 32) ^ static_cast<uint64_t>(static_cast<uint32_t>(qy)));
        curMeshLightLiveSig = hashMix(curMeshLightLiveSig, (static_cast<uint64_t>(static_cast<uint32_t>(qz)) << 32) ^ static_cast<uint64_t>(static_cast<uint32_t>(qr)));
    }
    if (cleanThrottleEligible && !playingNow && !timeChangedNow &&
        curSelHash == 0ull && gLastRtxSyncSelHash == 0ull &&
        curMeshLightLiveSig == gRtxUploadedMeshLightLiveSig &&
        (gFrameCounter - gLastRtxSyncFrame) < 120u) {
        gRtxDeformedThisFrame = false;
        gFrameProf.visHashMs = 0.0;
        gFrameProf.staticHashMs = 0.0;
        gFrameProf.dynCpuMs = 0.0;
        gFrameProf.rtxSyncMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tStart).count();
        return true;
    }

    const bool fastMotionVisThrottle = cleanThrottleEligible && gInInteractionThisFrame && !timeChangedNow && ((gFrameCounter & 7u) != 0u);
    const bool timelineVisSliceMode =
        gRtxUploadedHasAnyMesh &&
        (gRtxUploadedRev == gBucketRevision) &&
        (gRtxUploadedProxyRev == gRtxProxyRevision) &&
        !hasIsoFilter &&
        !gRtxUploadedHasIso &&
        (playingNow || timeChangedNow) &&
        (gActiveMeshMap.size() > 512u);

    bool forceExactVisHash = false;
    if (fastMotionVisThrottle) {
        if (gRtxSmoothMeshEnabled && gActiveMeshMap.size() <= 512u) {
            for (const auto& kv : gActiveMeshMap) {
                if (kv.second.visPlugsCached && readSmoothSigFast(kv.second) != kv.second.lastSmoothSig) {
                    forceExactVisHash = true;
                    break;
                }
            }
        }
    }

    uint64_t visHash = gRtxUploadedVisHash;
    if (!fastMotionVisThrottle || forceExactVisHash) {
        visHash = computeIsoKeyHash(hasIsoFilter, isoKeys);
        visHash = hashMix(visHash, gRtxSmoothMeshEnabled ? 0x13579bdfULL : 0x2468ace0ULL);
        unsigned visSliceIdx = 0u;
        const unsigned visFrameMod64 = gFrameCounter & 63u;
        for (auto& kv : gActiveMeshMap) {
            auto& ent = kv.second;
            bool v = false, pv = false, cs = false;
            int sm = ent.lastSmoothSig;
            const bool isBoundDyn = ent.isRtxBoundDyn;
            const bool canReuseCachedVis =
                timelineVisSliceMode &&
                ent.visPlugsCached &&
                !ent.hasAnimVis &&
                ((visSliceIdx & 63u) != visFrameMod64);
            ++visSliceIdx;
            if (canReuseCachedVis) {
                v = ent.cachedVis;
                pv = ent.cachedPv;
                cs = ent.cachedCs;
            } else {
                readVisFlagsCached(ent, v, pv, cs);
                sm = v ? readSmoothSigFast(ent) : 0;
                ent.lastSmoothSig = sm;
            }
            // Already-bound dynamic & rigid-instanced meshes handle animated visibility toggles in-place via 0.02ms
            // NaN-hiding or TLAS InstanceMask=0 (keep all 3 vis/pv/cs bits constant so vis toggles NEVER trigger OVERLAY!)
            uint64_t bits = isBoundDyn
                ? (7ULL | (static_cast<uint64_t>(sm) << 3u))
                : ((v ? 1ULL : 0ULL) | (pv ? 2ULL : 0ULL) | (cs ? 4ULL : 0ULL) | (static_cast<uint64_t>(sm) << 3u));
            visHash = hashMix(visHash, (kv.first * 1099511628211ULL) ^ (bits * 0xbf58476d1ce4e5b9ULL));
        }
        if (gHasNonToonObjects) {
            for (unsigned i = 0; i < gNonToonObjects.length(); ++i) {
                MDagPath dp;
                if (!gNonToonObjects.getDagPath(i, dp) || !dp.isValid()) continue;
                unsigned long long nk = dagPathKey(dp);
                if (gRtxRigidAnimKeys.count(nk) > 0) {
                    visHash = hashMix(visHash, (nk * 1099511628211ULL) ^ (15ULL * 0x94d049bb133111ebULL));
                    continue;
                }
                bool v = false, pv = false, cs = false;
                readVisFlags(dp, v, pv, cs);
                int sm = v ? readMeshSmoothSig(dp.node()) : 0;
                uint64_t bits = (v ? 1ULL : 0ULL) | (pv ? 2ULL : 0ULL) | (cs ? 4ULL : 0ULL) | (static_cast<uint64_t>(sm) << 3u);
                visHash = hashMix(visHash, (nk * 1099511628211ULL) ^ ((bits + 8ULL) * 0x94d049bb133111ebULL));
            }
        }
        for (const auto& pn : gRtxActiveProxyNodes) {
            if (!pn.dagPath.isValid()) continue;
            bool v = false, pv = false, cs = false;
            readVisFlags(pn.dagPath, v, pv, cs);
            uint64_t bits = (v ? 1ULL : 0ULL) | (pv ? 2ULL : 0ULL) | (cs ? 4ULL : 0ULL);
            visHash = hashMix(visHash, (pn.dagKey * 1099511628211ULL) ^ ((bits + 16ULL) * 0xbf58476d1ce4e5b9ULL));
        }
        if (gCachedHasInstancers || !gRtxLiveInstancers.empty()) {
            MStatus ist;
            MItDag itInst(MItDag::kDepthFirst, MFn::kInstancer, &ist);
            for (; ist && !itInst.isDone(); itInst.next()) {
                MDagPath dp;
                if (!itInst.getPath(dp) || !dp.isValid()) continue;
                bool v = false, pv = false, cs = false;
                readVisFlags(dp, v, pv, cs);
                uint64_t bits = (v ? 1ULL : 0ULL) | (pv ? 2ULL : 0ULL) | (cs ? 4ULL : 0ULL);
                visHash = hashMix(visHash, (dagPathKey(dp) * 1099511628211ULL) ^ ((bits + 24ULL) * 0x9e3779b97f4a7c15ULL));
            }
        }
    }
    auto tVisEnd = std::chrono::steady_clock::now();
    gFrameProf.visHashMs = std::chrono::duration<double, std::milli>(tVisEnd - tVisStart).count();

    gRtxDeformedThisFrame = false;

    uint64_t curMeshLightSig = 14695981039346656037ULL;
    std::unordered_set<unsigned long long> hiddenMeshLightSrcKeys;
    for (int mli = 0; mli < gPbrLightCount; ++mli) {
        if (gPbrLights[mli].type != 4 || !gPbrLights[mli].meshLightMeshPath.isValid()) continue;
        unsigned long long mk = dagPathKey(gPbrLights[mli].meshLightMeshPath);
        if (!gPbrLights[mli].meshLightShowOrig) {
            hiddenMeshLightSrcKeys.insert(mk);
        }
        uint32_t mPts = 0u, mPolys = 0u;
        MStatus mlSt;
        MFnMesh fnMl(gPbrLights[mli].meshLightMeshPath, &mlSt);
        if (mlSt) {
            mPts = static_cast<uint32_t>(fnMl.numVertices(&mlSt));
            mPolys = static_cast<uint32_t>(fnMl.numPolygons(&mlSt));
            const float* rawP = fnMl.getRawPoints(&mlSt);
            if (mlSt && rawP && mPts > 0u) {
                const uint32_t idxs[3] = { 0u, mPts / 2u, mPts - 1u };
                for (uint32_t si : idxs) {
                    for (int c = 0; c < 3; ++c) {
                        uint32_t bits = 0u;
                        std::memcpy(&bits, &rawP[si * 3u + c], sizeof(uint32_t));
                        curMeshLightSig ^= bits;
                        curMeshLightSig *= 1099511628211ULL;
                    }
                }
            }
        }
        const uint64_t showOrigBit = gPbrLights[mli].meshLightShowOrig ? (1ULL << 56) : 0ULL;
        curMeshLightSig ^= (mk * 1099511628211ULL) ^ showOrigBit ^ (static_cast<uint64_t>(mli) << 40) ^ (static_cast<uint64_t>(mPts) << 16) ^ mPolys;
        curMeshLightSig *= 1099511628211ULL;
    }

    bool fullRebuildNeeded = (gRtxUploadedRev != gBucketRevision)
                          || (gRtxUploadedVisHash != visHash)
                          || (gRtxUploadedProxyRev != gRtxProxyRevision)
                          || (gRtxUploadedMeshLightSig != curMeshLightSig);

    // Avoid infinite 300ms+ re-extraction loop if a previous uploadScene failed (e.g. VRAM OOM)
    // until scene revision / visibility / proxy revision actually changes!
    if (fullRebuildNeeded && gRtxHasUploadFailure &&
        gRtxFailedRev == gBucketRevision &&
        gRtxFailedVisHash == visHash &&
        gRtxFailedProxyRev == gRtxProxyRevision) {
        gFrameProf.rtxSyncMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tStart).count();
        return false;
    }

    // FAST PATH 0 (<0.1ms CPU, zero GPU stall): Material-only update (zero mesh extraction, zero BLAS/TLAS rebuild!)
    if (!fullRebuildNeeded && gRtxUploadedHasAnyMesh && gRtxUploadedMatRev != gMaterialRevision) {
        gRtxAsync.waitIdle();
        auto tMatStart = std::chrono::steady_clock::now();
        std::vector<reatoon_rtx::RtxMaterial> mats;
        std::vector<reatoon_rtx::RtxTextureUpload> texs;
        buildRtxMaterialsAndTextures(mats, texs);
        appendLiveMeshLightMaterials(mats);
        if (gRtxEngine.updateMaterials(mats, texs)) {
            auto tMatEnd = std::chrono::steady_clock::now();
            auto ms = [](auto a, auto b) { return std::chrono::duration<double, std::milli>(b - a).count(); };
            std::ostringstream oss;
            oss << "FAST_MAT matUpload=" << static_cast<int>(ms(tMatStart, tMatEnd))
                << "ms mats=" << mats.size() << " tex=" << texs.size();
            gRtxPerfLog = oss.str();
            gRtxUploadedMatRev = gMaterialRevision;
            gRtxDeformedThisFrame = true;
            gFrameProf.rtxSyncMs = ms(tStart, tMatEnd);
            return true;
        }
        fullRebuildNeeded = true;
    }

    // Collect currently selected mesh DAG keys once (including descendant meshes under selected groups/controllers!)
    std::unordered_set<unsigned long long> selectedStaticKeys;
    {
        MSelectionList curSel;
        if (MGlobal::getActiveSelectionList(curSel) && curSel.length() > 0) {
            for (unsigned si = 0; si < curSel.length() && selectedStaticKeys.size() < 512u; ++si) {
                MDagPath sp;
                if (!curSel.getDagPath(si, sp) || !sp.isValid()) continue;
                if (sp.node().hasFn(MFn::kMesh)) {
                    selectedStaticKeys.insert(dagPathKey(sp));
                } else {
                    MStatus ditSt;
                    MItDag itSub(MItDag::kDepthFirst, MFn::kMesh, &ditSt);
                    if (ditSt && itSub.reset(sp, MItDag::kDepthFirst, MFn::kMesh)) {
                        for (; !itSub.isDone() && selectedStaticKeys.size() < 512u; itSub.next()) {
                            MDagPath cp;
                            if (itSub.getPath(cp) && cp.isValid()) {
                                selectedStaticKeys.insert(dagPathKey(cp));
                            }
                        }
                    }
                }
            }
        }
    }

    // Check if any non-bound overlay mesh moved -> trigger lightweight overlay update (not full base rebuild!)
    bool overlayPoseMoved = false;
    if (!fullRebuildNeeded && gRtxUploadedHasAnyMesh && !gRtxOverlayPoseHashes.empty()) {
        for (const auto& kv : gRtxOverlayPoseHashes) {
            auto itM = gActiveMeshMap.find(kv.first);
            if (itM == gActiveMeshMap.end()) { overlayPoseMoved = true; break; }
            uint32_t np = 0, nf = 0;
            if (computeMeshPoseHash(itM->second.dagPath, np, nf) != kv.second) {
                overlayPoseMoved = true;
                break;
            }
        }
        if (overlayPoseMoved) fullRebuildNeeded = true;
    }

    // Smart static pose/UV check:
    // - Selected static meshes: full-vertex hash + live in-place UV patch EVERY frame (zero BLAS refit on UV edit!)
    // - Edited static meshes promote to gRtxOverlayDynKeys so existing rigged characters' dynBlas is NEVER rebuilt!
    // - Unselected static meshes: rotating quick-hash slice (1/4th on throttled frames) + 1/16th full-hash slice
    auto tStaticStart = std::chrono::steady_clock::now();
    if (!fullRebuildNeeded && gRtxUploadedHasAnyMesh && !gRtxStaticPoseHashes.empty()) {
        bool promotedStatic = false;
        unsigned sliceIdx = 0u;
        const bool steadyPlayback = playingNow || (timeChangedNow && selectedStaticKeys.empty() && (gRtxConsecDeformFrames >= 1u));
        const bool orbitOnlyCheckSel = !playingNow && !timeChangedNow && !selectedStaticKeys.empty() && (gSceneGeomGeneration == gRtxUploadedGeomGen);
        const unsigned frameMod64 = gFrameCounter & 63u;
        const unsigned frameMod16 = gFrameCounter & 15u;
        const unsigned frameMod4 = gFrameCounter & 3u;
        for (const auto& kv : gActiveMeshMap) {
            auto itH = gRtxStaticPoseHashes.find(kv.first);
            if (itH == gRtxStaticPoseHashes.end()) continue;
            const bool isSel = (selectedStaticKeys.count(kv.first) > 0);
            if (orbitOnlyCheckSel && !isSel) { ++sliceIdx; continue; }
            bool needFull = isSel || (!steadyPlayback && ((sliceIdx & 15u) == frameMod16));
            bool needQuick = (!needFull) && (steadyPlayback ? ((sliceIdx & 63u) == frameMod64) : (!fastMotionVisThrottle || ((sliceIdx & 3u) == frameMod4)));
            ++sliceIdx;
            if (needQuick) {
                auto itQ = gRtxStaticQuickHashes.find(kv.first);
                uint64_t qh = computeMeshQuickHash(kv.second.dagPath);
                if (itQ == gRtxStaticQuickHashes.end() || qh != itQ->second) {
                    needFull = true;
                }
            }
            if (needFull) {
                uint32_t np = 0, nf = 0;
                uint64_t ch = computeMeshPoseHash(kv.second.dagPath, np, nf);
                if (ch != itH->second) {
                    if (gRtxHasBaseLayout && gRtxBaseStaticMeshes.count(kv.first) > 0) {
                        gRtxOverlayDynKeys.insert(kv.first);
                    } else {
                        gRtxDynamicMeshKeys.insert(kv.first);
                    }
                    promotedStatic = true;
                } else if (isSel) {
                    // Live zero-BLAS-refit UV-only patch directly into static GPU VB!
                    auto itRec = gRtxBaseStaticMeshes.find(kv.first);
                    auto itCache = gRtxMeshGeomCache.find(kv.first);
                    if (itRec != gRtxBaseStaticMeshes.end() && itCache != gRtxMeshGeomCache.end() &&
                        !itCache->second.cornerUvIds.empty() &&
                        itCache->second.vertices.size() == itRec->second.vertCount &&
                        itCache->second.cornerUvIds.size() == itRec->second.vertCount) {
                        MStatus uSt;
                        MFnMesh fnM(kv.second.dagPath, &uSt);
                        if (uSt) {
                            MFloatArray u0, v0, u1, v1;
                            uint64_t curUvHash = computeMeshUvHash(fnM, itCache->second.uvSet0, itCache->second.uvSet1, &u0, &v0, &u1, &v1);
                            if (curUvHash != itRec->second.uvHash) {
                                const uint32_t nUv0 = std::min(u0.length(), v0.length());
                                std::vector<float> u0Raw(nUv0), v0Raw(nUv0);
                                if (nUv0 > 0u) { u0.get(u0Raw.data()); v0.get(v0Raw.data()); }
                                const bool hasUv1 = (!itCache->second.cornerUv1Ids.empty() && u1.length() > 0 && v1.length() > 0);
                                const uint32_t nUv1 = hasUv1 ? std::min(u1.length(), v1.length()) : 0u;
                                std::vector<float> u1Raw(nUv1), v1Raw(nUv1);
                                if (nUv1 > 0u) { u1.get(u1Raw.data()); v1.get(v1Raw.data()); }
                                auto* dstV = itCache->second.vertices.data();
                                const int32_t* cu0 = itCache->second.cornerUvIds.data();
                                const int32_t* cu1 = hasUv1 ? itCache->second.cornerUv1Ids.data() : nullptr;
                                const uint32_t vc = itRec->second.vertCount;
                                auto patchRange = [&](uint32_t s, uint32_t e) {
                                    for (uint32_t k = s; k < e; ++k) {
                                        int32_t uid = cu0[k];
                                        float uu = 0.0f, vv = 0.0f;
                                        if (uid >= 0 && static_cast<uint32_t>(uid) < nUv0) {
                                            uu = u0Raw[uid]; vv = v0Raw[uid];
                                        }
                                        dstV[k].uv[0] = uu; dstV[k].uv[1] = vv;
                                        if (hasUv1) {
                                            int32_t uid1 = cu1[k];
                                            if (uid1 >= 0 && static_cast<uint32_t>(uid1) < nUv1) {
                                                dstV[k].setUv1(u1Raw[uid1], v1Raw[uid1]);
                                            } else {
                                                dstV[k].setUv1(uu, vv);
                                            }
                                        } else {
                                            dstV[k].setUv1(uu, vv);
                                        }
                                    }
                                };
                                if (vc >= 8192u) {
                                    const uint32_t nChunks = (vc + 4095u) / 4096u;
                                    gWorkerPool.parallelFor(nChunks, [&](uint32_t ci) {
                                        patchRange(ci * 4096u, std::min((ci + 1u) * 4096u, vc));
                                    });
                                } else {
                                    patchRange(0u, vc);
                                }
                                gRtxAsync.waitIdle();
                                if (gRtxEngine.updateStaticVerticesRange(itRec->second.globalVertStart, dstV, vc)) {
                                    itRec->second.uvHash = curUvHash;
                                    itCache->second.uvHash = curUvHash;
                                    gRtxDeformedThisFrame = true;
                                }
                            }
                        }
                    }
                }
            }
        }
        // If any static mesh just started moving (e.g., first frame of timeline playback), immediately sweep
        // ALL remaining static meshes in this same frame so every moving rigid part promotes in ONE single
        // incremental OV_DYN_FAST pass instead of triggering 16 consecutive rebuilds across 16 slices!
        if (promotedStatic) {
            for (const auto& kv : gActiveMeshMap) {
                auto itH = gRtxStaticPoseHashes.find(kv.first);
                if (itH == gRtxStaticPoseHashes.end()) continue;
                if (gRtxOverlayDynKeys.count(kv.first) > 0 || gRtxDynamicMeshKeys.count(kv.first) > 0) continue;
                auto itQ = gRtxStaticQuickHashes.find(kv.first);
                if (itQ != gRtxStaticQuickHashes.end() && computeMeshQuickHash(kv.second.dagPath) == itQ->second) continue;
                uint32_t np = 0, nf = 0;
                if (computeMeshPoseHash(kv.second.dagPath, np, nf) != itH->second) {
                    if (gRtxHasBaseLayout && gRtxBaseStaticMeshes.count(kv.first) > 0) {
                        gRtxOverlayDynKeys.insert(kv.first);
                    } else {
                        gRtxDynamicMeshKeys.insert(kv.first);
                    }
                }
            }
            fullRebuildNeeded = true;
            gRtxDeformedThisFrame = true;
        }
    }
    auto tStaticEnd = std::chrono::steady_clock::now();
    gFrameProf.staticHashMs = std::chrono::duration<double, std::milli>(tStaticEnd - tStaticStart).count();

    // FAST PATH (<0.5ms CPU + zero-stall fused GPU BLAS Refit / zero-BLAS UV patch in renderFrame):
    if (!fullRebuildNeeded && gRtxUploadedHasAnyMesh) {
        bool dynPosChanged = false, dynUvChanged = false;
        uint32_t dirtyStart = 0u, dirtyCount = 0u;
        bool ovPosChanged = false, ovUvChanged = false;
        uint32_t ovStart = 0u, ovCount = 0u;
        auto tRefitStart = std::chrono::steady_clock::now();
        reatoon_rtx::RtxVertex* directDynStage = (!gRtxAsync.isBusy() && !gRtxDynVerts.empty())
            ? gRtxEngine.beginDynamicStaging(gRtxDynVerts.data(), static_cast<uint32_t>(gRtxDynVerts.size()))
            : nullptr;
        int dynRes = updateMeshBindingsCpu(gRtxDynBindings, gRtxDynVerts, selectedStaticKeys, false, dynPosChanged, dynUvChanged, dirtyStart, dirtyCount, hasIsoFilter, &isoKeys, directDynStage);
        reatoon_rtx::RtxVertex* directOvStage = (dynRes >= 0 && !gRtxAsync.isBusy() && !gRtxOverlayDynVerts.empty())
            ? gRtxEngine.beginOverlayStaging(gRtxOverlayDynVerts.data(), static_cast<uint32_t>(gRtxOverlayDynVerts.size()))
            : nullptr;
        int ovRes = (dynRes >= 0)
            ? updateMeshBindingsCpu(gRtxOverlayDynBindings, gRtxOverlayDynVerts, selectedStaticKeys, false, ovPosChanged, ovUvChanged, ovStart, ovCount, hasIsoFilter, &isoKeys, directOvStage)
            : 0;
        auto tDynCpuEnd = std::chrono::steady_clock::now();
        gFrameProf.dynCpuMs = std::chrono::duration<double, std::milli>(tDynCpuEnd - tRefitStart).count();
        if (dynRes < 0 || ovRes < 0) {
            fullRebuildNeeded = true;
        } else {
            if (dynRes == 1 && (dynPosChanged || dynUvChanged)) {
                gRtxAsync.waitIdle();
                bool okDyn = directDynStage
                    ? gRtxEngine.commitDynamicStaging(static_cast<uint32_t>(gRtxDynVerts.size()), dirtyStart, dirtyCount, !dynPosChanged)
                    : gRtxEngine.updateDynamicVertices(gRtxDynVerts.data(), static_cast<uint32_t>(gRtxDynVerts.size()), dirtyStart, dirtyCount, !dynPosChanged);
                if (okDyn) {
                    gRtxDeformedThisFrame = true;
                } else {
                    fullRebuildNeeded = true;
                }
            }
            if (!fullRebuildNeeded && ovRes == 1 && (ovPosChanged || ovUvChanged)) {
                gRtxAsync.waitIdle();
                bool okOv = directOvStage
                    ? gRtxEngine.commitOverlayStaging(static_cast<uint32_t>(gRtxOverlayDynVerts.size()), ovStart, ovCount, !ovPosChanged)
                    : gRtxEngine.updateOverlayVertices(gRtxOverlayDynVerts.data(), static_cast<uint32_t>(gRtxOverlayDynVerts.size()), ovStart, ovCount, !ovPosChanged);
                if (okOv) {
                    gRtxDeformedThisFrame = true;
                } else {
                    fullRebuildNeeded = true;
                }
            }
            auto tInstStart = std::chrono::steady_clock::now();
            double instUpdateMs = 0.0;
            if (!fullRebuildNeeded && (!gRtxLiveProxies.empty() || !gRtxLiveInstancers.empty() || !gRtxLiveRigidMeshes.empty() || !gRtxLiveMeshLights.empty())) {
                const bool skipStaticInstancers = gRtxLiveProxies.empty() && gRtxLiveRigidMeshes.empty() && gRtxLiveMeshLights.empty() && allLiveInstancersConfirmedStatic();
                if (!skipStaticInstancers) {
                    std::vector<reatoon_rtx::RtxInstanceDesc> liveInsts;
                    uint64_t instHash = 0ull;
                    bool unknownProto = false;
                    collectLiveInstances(liveInsts, instHash, unknownProto);
                    if (unknownProto) {
                        fullRebuildNeeded = true;
                    } else if (instHash != gRtxUploadedInstHash) {
                        gRtxAsync.waitIdle();
                        if (gRtxEngine.updateInstances(liveInsts)) {
                            gRtxUploadedInstHash = instHash;
                            gRtxUploadedMeshLightLiveSig = curMeshLightLiveSig;
                            gRtxDeformedThisFrame = true;
                        } else {
                            fullRebuildNeeded = true;
                        }
                    } else {
                        gRtxUploadedMeshLightLiveSig = curMeshLightLiveSig;
                    }
                }
                instUpdateMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tInstStart).count();
            }
            if (!fullRebuildNeeded) {
                auto tRefitEnd = std::chrono::steady_clock::now();
                auto ms = [](auto a, auto b) { return std::chrono::duration<double, std::milli>(b - a).count(); };
                if (gRtxDeformedThisFrame) {
                    ++gRtxConsecDeformFrames;
                    std::ostringstream oss;
                    oss << "FAST_UPDATE total=" << ms(tRefitStart, tRefitEnd)
                        << "ms dynCpu=" << gFrameProf.dynCpuMs
                        << "ms (vis=" << gDynSubVisMs
                        << " nv=" << gDynSubNvMs
                        << " pts=" << gDynSubPtsMs
                        << " norm=" << gDynSubNormMs
                        << " sm=" << gDynSubSmoothMs
                        << " wrk=" << gDynSubWorkMs
                        << " cnt=" << gDynSubSmCnt << "/" << gDynSubRawNCnt << "/" << gDynSubFbNCnt << ")"
                        << " inst=" << instUpdateMs
                        << "ms dynVerts=" << dirtyCount << "/" << gRtxDynVerts.size()
                        << " ovVerts=" << ovCount << "/" << gRtxOverlayDynVerts.size()
                        << " rigid=" << gRtxLiveRigidMeshes.size()
                        << " proxies=" << gRtxLiveProxies.size()
                        << " instancers=" << gRtxLiveInstancers.size();
                    gRtxPerfLog = oss.str();
                } else {
                    gRtxConsecDeformFrames = 0u;
                }
                gRtxUploadedGeomGen = gSceneGeomGeneration;
                gLastRtxSyncTime = curTimeNow;
                gLastRtxSyncFrame = gFrameCounter;
                gLastRtxSyncSelHash = curSelHash;
                gFrameProf.rtxSyncMs = ms(tStart, tRefitEnd);
                return true;
            }
        }
    }

    if (!fullRebuildNeeded) {
        gLastRtxSyncTime = curTimeNow;
        gLastRtxSyncFrame = gFrameCounter;
        gLastRtxSyncSelHash = curSelHash;
        gFrameProf.rtxSyncMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tStart).count();
        return gRtxUploadedHasAnyMesh;
    }

    auto computeNonToonHash = [&]() -> uint64_t {
        uint64_t h = 0x517cc1b727220a95ULL;
        if (!gHasNonToonObjects) return h;
        for (unsigned i = 0; i < gNonToonObjects.length(); ++i) {
            MDagPath dp;
            if (!gNonToonObjects.getDagPath(i, dp) || !dp.isValid()) continue;
            bool v = false, pv = false, cs = false;
            readVisFlags(dp, v, pv, cs);
            int sm = v ? readMeshSmoothSig(dp.node()) : 0;
            uint64_t bits = (v ? 1ULL : 0ULL) | (pv ? 2ULL : 0ULL) | (cs ? 4ULL : 0ULL) | (static_cast<uint64_t>(sm) << 3u);
            h = hashMix(h, (dagPathKey(dp) * 1099511628211ULL) ^ ((bits + 8ULL) * 0x94d049bb133111ebULL));
        }
        return h;
    };
    const uint64_t curNonToonHash = computeNonToonHash();

    auto computeProxyInstHash = [&]() -> uint64_t {
        uint64_t h = 0x3c6ef372fe94f82bULL;
        for (const auto& pn : gRtxActiveProxyNodes) {
            if (!pn.dagPath.isValid()) continue;
            bool v = false, pv = false, cs = false;
            readVisFlags(pn.dagPath, v, pv, cs);
            uint64_t bits = (v ? 1ULL : 0ULL) | (pv ? 2ULL : 0ULL) | (cs ? 4ULL : 0ULL);
            h = hashMix(h, (pn.dagKey * 1099511628211ULL) ^ ((bits + 16ULL) * 0xbf58476d1ce4e5b9ULL));
        }
        if (gCachedHasInstancers || !gRtxLiveInstancers.empty()) {
            MStatus ist;
            MItDag itInst(MItDag::kDepthFirst, MFn::kInstancer, &ist);
            for (; ist && !itInst.isDone(); itInst.next()) {
                MDagPath dp;
                if (!itInst.getPath(dp) || !dp.isValid()) continue;
                bool v = false, pv = false, cs = false;
                readVisFlags(dp, v, pv, cs);
                uint64_t bits = (v ? 1ULL : 0ULL) | (pv ? 2ULL : 0ULL) | (cs ? 4ULL : 0ULL);
                h = hashMix(h, (dagPathKey(dp) * 1099511628211ULL) ^ ((bits + 24ULL) * 0x9e3779b97f4a7c15ULL));
            }
        }
        return h;
    };
    const uint64_t curProxyInstHash = computeProxyInstHash();

    // FAST PATH 1A (OVERLAY) & 1B (DYN_OVERLAY):
    // - 1A (~1-3ms): mesh add, overlay move/delete, whole-mesh shader re-assignment (zero Static/Dyn BLAS rebuild!)
    // - 1B (~3-12ms): first vertex edit on static mesh (DXR 1.1 NaN-retire + promote to Dyn BLAS),
    //                 dynamic topology edit (extrude/bevel/delete face -> rebuild ONLY Dyn BLAS!),
    //                 or deleting/hiding a static mesh — ZERO Base Static BLAS rebuild!
    if (gRtxUploadedHasAnyMesh && gRtxHasBaseLayout && !gRtxBaseStaticMeshes.empty()
        && gRtxUploadedProxyRev == gRtxProxyRevision
        && gRtxUploadedMeshLightSig == curMeshLightSig
        && !(gRtxUploadedHasIso && !hasIsoFilter)) {
        const unsigned curNonToonCount = gHasNonToonObjects ? gNonToonObjects.length() : 0u;
        bool canUseFastBase = (curNonToonCount == gRtxBaseNonToonCount)
                           && (curNonToonHash == gRtxBaseNonToonHash)
                           && (curProxyInstHash == gRtxBaseProxyInstHash);
        // Ensure no non-Arnold mesh is dynamic (if so, fall back to full uploadScene)
        if (canUseFastBase && gHasNonToonObjects) {
            for (unsigned i = 0; i < gNonToonObjects.length(); ++i) {
                MDagPath dp;
                if (!gNonToonObjects.getDagPath(i, dp) || !dp.isValid()) continue;
                unsigned long long k = dagPathKey(dp);
                if (gRtxDynamicMeshKeys.count(k) > 0) {
                    canUseFastBase = false;
                    break;
                }
            }
        }
        if (canUseFastBase) {
            std::vector<reatoon_rtx::RtxMaterial> mats;
            std::vector<reatoon_rtx::RtxTextureUpload> texs;
            buildRtxMaterialsAndTextures(mats, texs);
            appendLiveMeshLightMaterials(mats);

            auto isBucketNonOpaque = [&](int bIdx) -> bool {
                if (bIdx < 0 || static_cast<size_t>(bIdx) >= mats.size()) return false;
                const auto& m = mats[bIdx];
                return (m.opacity < 0.995f) || (m.opacityTexIdx >= 0);
            };

            std::vector<reatoon_rtx::RtxTriMatPatch> triMatPatches;
            std::vector<std::pair<unsigned long long, int>> patchedBuckets;
            std::vector<reatoon_rtx::RtxVertRange> retiredStaticVertRanges;
            std::unordered_set<unsigned long long> retiredStaticKeys;
            bool needDynRebuild = false;

            // Inspect every base static mesh: keep unchanged ones (O(1) quickHash!), patch shader-only changes,
            // and NaN-retire any promoted, edited, deleted, or visibility/class-changed static mesh!
            for (const auto& bkv : gRtxBaseStaticMeshes) {
                const auto& rec = bkv.second;
                auto retireThis = [&](int promoteMode) {
                    // promoteMode: 0=none, 1=overlayDyn (fast! keeps existing dynBlas untouched!), 2=dyn
                    if (rec.vertCount > 0u) {
                        retiredStaticVertRanges.push_back({ rec.globalVertStart, rec.vertCount });
                    }
                    retiredStaticKeys.insert(rec.key);
                    if (promoteMode == 1) {
                        gRtxOverlayDynKeys.insert(rec.key);
                    } else if (promoteMode == 2) {
                        gRtxDynamicMeshKeys.insert(rec.key);
                        needDynRebuild = true;
                    }
                };

                auto itM = gActiveMeshMap.find(rec.key);
                if (itM == gActiveMeshMap.end()) {
                    retireThis(0);
                    continue;
                }
                if (gRtxOverlayDynKeys.count(rec.key) > 0) {
                    retireThis(1);
                    continue;
                }
                if (gRtxDynamicMeshKeys.count(rec.key) > 0) {
                    retireThis(2);
                    continue;
                }
                auto& entry = itM->second;
                bool v = false, pv = false, cs = false;
                if (timelineVisSliceMode && entry.visPlugsCached && !entry.hasAnimVis) {
                    v = entry.cachedVis;
                    pv = entry.cachedPv;
                    cs = entry.cachedCs;
                } else {
                    readVisFlagsCached(entry, v, pv, cs);
                }
                uint8_t vb = static_cast<uint8_t>((v ? 1u : 0u) | (pv ? 2u : 0u) | (cs ? 4u : 0u));
                if (vb != rec.visBits) {
                    retireThis(0);
                    continue;
                }
                // Static poses for unselected meshes were already checked above in staticHash (avoid duplicate 7,700-mesh scan!)
                const bool needPoseCheck = (selectedStaticKeys.count(rec.key) > 0) || (!timelineVisSliceMode && (gRtxUploadedRev != gBucketRevision));
                if (needPoseCheck) {
                    auto itQ = gRtxStaticQuickHashes.find(rec.key);
                    if (selectedStaticKeys.count(rec.key) > 0 || itQ == gRtxStaticQuickHashes.end() || computeMeshQuickHash(entry.dagPath) != itQ->second) {
                        uint32_t curNPts = 0, curNPolys = 0;
                        uint64_t curPHash = computeMeshPoseHash(entry.dagPath, curNPts, curNPolys);
                        if (curPHash != rec.poseHash) {
                            retireThis(1);
                            continue;
                        }
                    }
                }
                if (rec.isPartial) {
                    if (entry.fullBucket >= 0 || entry.partialBuckets.empty() || entry.fullBucket != rec.fullBucket) {
                        retireThis(0);
                        continue;
                    }
                } else {
                    if (entry.fullBucket < 0 || !entry.partialBuckets.empty()) {
                        retireThis(0);
                        continue;
                    }
                    if (entry.fullBucket != rec.fullBucket) {
                        bool nowNonOpaque = isBucketNonOpaque(entry.fullBucket);
                        if (nowNonOpaque != !rec.opaque) {
                            retireThis(0);
                            continue;
                        }
                        reatoon_rtx::RtxTriMatPatch patch;
                        patch.firstTri = rec.globalFirstTri;
                        patch.triMats.assign(rec.triCount, (rec.objId << 16u) | (static_cast<uint32_t>(entry.fullBucket) & 0xFFFFu));
                        triMatPatches.push_back(std::move(patch));
                        patchedBuckets.emplace_back(rec.key, entry.fullBucket);
                    }
                }
            }

            // Check whether existing dynamic meshes were deleted or changed topology/smoothSig
            // (Visibility toggles on already-bound dynamic meshes are handled live via 0.02ms NaN-hiding!)
            if (!needDynRebuild) {
                for (unsigned long long dk : gRtxBaseDynKeys) {
                    auto itM = gActiveMeshMap.find(dk);
                    if (itM == gActiveMeshMap.end()) {
                        needDynRebuild = true;
                        break;
                    }
                }
            }
            if (!needDynRebuild) {
                for (const auto& b : gRtxDynBindings) {
                    if (!b.dagPath.isValid()) { needDynRebuild = true; break; }
                    MStatus dst;
                    MFnMesh fnD(b.dagPath, &dst);
                    if (!dst || static_cast<uint32_t>(std::max(fnD.numVertices(&dst), 0)) != b.numPts ||
                        static_cast<uint32_t>(std::max(fnD.numPolygons(&dst), 0)) != b.numPolys ||
                        readMeshSmoothSig(b.dagPath.node()) != b.smoothSig) {
                        needDynRebuild = true;
                        break;
                    }
                }
            }
            // Also check if any visible/isolated dynamic key is not yet in gRtxBaseDynKeys
            if (!needDynRebuild) {
                for (unsigned long long dk : gRtxDynamicMeshKeys) {
                    auto itM = gActiveMeshMap.find(dk);
                    if (itM != gActiveMeshMap.end() && gRtxBaseDynKeys.count(dk) == 0) {
                        bool v = false, pv = false, cs = false;
                        readVisFlagsCached(itM->second, v, pv, cs);
                        if (v && (pv || cs)) {
                            needDynRebuild = true;
                            break;
                        }
                    }
                }
            }

            // Sync existing dynamic meshes to the current frame's pose BEFORE FAST PATH 1A (updateOverlay)
            // or FAST PATH 1B (updateDynamicAndOverlay with reuseExistingDyn=true).
            // Both GPU methods flush pendingDynRefit inside the same command list before rebuilding TLAS,
            // preventing stale previous-frame character/rig poses ("ghost silhouettes") when a visibility toggle
            // or overlay update coincides with a timeline frame change.
            if (!needDynRebuild && !gRtxDynBindings.empty()) {
                bool dynPosChg = false, dynUvChg = false;
                uint32_t dStart = 0u, dCount = 0u;
                gRtxAsync.waitIdle();
                reatoon_rtx::RtxVertex* directStage = gRtxEngine.beginDynamicStaging(
                    gRtxDynVerts.data(), static_cast<uint32_t>(gRtxDynVerts.size()));
                int dRes = updateMeshBindingsCpu(
                    gRtxDynBindings, gRtxDynVerts, selectedStaticKeys, false,
                    dynPosChg, dynUvChg, dStart, dCount, hasIsoFilter, &isoKeys, directStage);
                if (dRes < 0) {
                    needDynRebuild = true;
                } else if (dRes == 1 && (dynPosChg || dynUvChg)) {
                    bool okDyn = directStage
                        ? gRtxEngine.commitDynamicStaging(static_cast<uint32_t>(gRtxDynVerts.size()), dStart, dCount, !dynPosChg)
                        : gRtxEngine.updateDynamicVertices(gRtxDynVerts.data(), static_cast<uint32_t>(gRtxDynVerts.size()), dStart, dCount, !dynPosChg);
                    if (!okDyn) {
                        needDynRebuild = true;
                    }
                }
            }

            // FAST PATH 1A: Pure Overlay + triMat patch (no static retirement, no dynamic BLAS rebuild, no overlay-dyn bindings)
            if (!needDynRebuild && retiredStaticKeys.empty() && gRtxOverlayDynKeys.empty()) {
                reatoon_rtx::RtxGeometryGroup ovBoth, ovShadow, ovPrimary;
                std::unordered_map<unsigned long long, uint64_t> nextOverlayPoses;
                for (auto& kv : gActiveMeshMap) {
                    if (gRtxBaseStaticMeshes.count(kv.first) > 0 || gRtxBaseDynKeys.count(kv.first) > 0 || gRtxRigidAnimKeys.count(kv.first) > 0) continue;
                    auto& entry = kv.second;
                    if (isLegacyMeshLightPath(entry.dagPath)) continue;
                    if (hiddenMeshLightSrcKeys.count(kv.first) > 0) continue;
                    bool v = false, pv = false, cs = false;
                    readVisFlagsCached(entry, v, pv, cs);
                    if (!v) continue;
                    reatoon_rtx::RtxGeometryGroup* dstGrp = nullptr;
                    if (pv && cs) dstGrp = &ovBoth;
                    else if (!pv && cs) dstGrp = &ovShadow;
                    else if (pv && !cs) dstGrp = &ovPrimary;
                    if (!dstGrp) continue;
                    uint32_t np = 0, nf = 0;
                    uint64_t pHash = computeMeshPoseHash(entry.dagPath, np, nf);
                    if (extractMeshToRtxGroup(
                            entry.dagPath,
                            entry.fullBucket,
                            entry.partialBuckets.empty() ? nullptr : &entry.partialBuckets,
                            mats,
                            *dstGrp,
                            nullptr,
                            nullptr,
                            registerRtxLightLinkObj(entry.dagPath))) {
                        nextOverlayPoses[kv.first] = pHash;
                    }
                }
                std::vector<reatoon_rtx::RtxInstanceDesc> liveInsts;
                uint64_t curInstHash = 0ull;
                bool unknownProto = false;
                collectLiveInstances(liveInsts, curInstHash, unknownProto);
                auto tOvExtract = std::chrono::steady_clock::now();
                if (!unknownProto) gRtxAsync.waitIdle();
                if (!unknownProto && gRtxEngine.updateOverlay(ovBoth, ovShadow, ovPrimary, mats, texs, triMatPatches, liveInsts)) {
                    for (const auto& pb : patchedBuckets) {
                        gRtxBaseStaticMeshes[pb.first].fullBucket = pb.second;
                    }
                    gRtxOverlayPoseHashes = std::move(nextOverlayPoses);
                    gRtxOverlayDynBindings.clear();
                    gRtxOverlayDynVerts.clear();
                    auto tOvUpload = std::chrono::steady_clock::now();
                    auto ms = [](auto a, auto b) { return std::chrono::duration<double, std::milli>(b - a).count(); };
                    size_t ovTris = ovBoth.opaqueTriMats.size() + ovBoth.nonOpaqueTriMats.size()
                                  + ovShadow.opaqueTriMats.size() + ovShadow.nonOpaqueTriMats.size()
                                  + ovPrimary.opaqueTriMats.size() + ovPrimary.nonOpaqueTriMats.size();
                    std::ostringstream oss;
                    oss << "OVERLAY extract=" << static_cast<int>(ms(tSky, tOvExtract))
                        << "ms gpuUpload+BVH=" << static_cast<int>(ms(tOvExtract, tOvUpload))
                        << "ms ovMeshes=" << gRtxOverlayPoseHashes.size()
                        << " ovTris=" << ovTris
                        << " patches=" << triMatPatches.size();
                    gRtxPerfLog = oss.str();
                    gRtxUploadedRev = gBucketRevision;
                    gRtxUploadedGeomGen = gSceneGeomGeneration;
                    gRtxUploadedVisHash = visHash;
                    gRtxUploadedHasIso = hasIsoFilter;
                    gRtxUploadedMatRev = gMaterialRevision;
                    gRtxUploadedInstHash = curInstHash;
                    gRtxDeformedThisFrame = true;
                    gLastRtxSyncTime = curTimeNow;
                    gLastRtxSyncFrame = gFrameCounter;
                    gLastRtxSyncSelHash = curSelHash;
                    gFrameProf.rtxSyncMs = ms(tStart, tOvUpload);
                    return true;
                }
            } else {
                // FAST PATH 1B (DYN_OVERLAY): NaN-retire any promoted/deleted static meshes + rebuild ONLY changed BLASes!
                // When !needDynRebuild, reuseExistingDyn=true keeps all rigged characters' dynBlas untouched (~75% faster!).
                const bool reuseExistingDyn = !needDynRebuild;
                reatoon_rtx::RtxGeometryGroup dynBoth, dynShadow, dynPrimary;
                reatoon_rtx::RtxGeometryGroup ovBoth, ovShadow, ovPrimary;
                std::vector<RtxDynMeshBinding> nextDynBindings;
                std::unordered_set<unsigned long long> nextBaseDynKeys;
                std::vector<RtxDynMeshBinding> nextOvDynBindings;
                std::unordered_map<unsigned long long, uint64_t> nextOverlayPoses;

                auto computeEntryMatSig = [&](const MeshMaterialLookup& ent, const std::vector<reatoon_rtx::RtxMaterial>& mList) -> uint64_t {
                    auto nonOp = [&](int bIdx) -> uint64_t {
                        if (bIdx < 0 || static_cast<size_t>(bIdx) >= mList.size()) return 0ull;
                        const auto& m = mList[bIdx];
                        return ((m.opacity < 0.995f) || (m.opacityTexIdx >= 0)) ? 1ull : 0ull;
                    };
                    uint64_t sig = rtxHashMix64(static_cast<uint64_t>(static_cast<uint32_t>(ent.fullBucket + 1)), nonOp(ent.fullBucket));
                    sig = rtxHashMix64(sig, bucketDispHash(ent.fullBucket));
                    if (ent.fullBucket < 0) {
                        for (const auto& pb : ent.partialBuckets) {
                            sig = rtxHashMix64(sig, static_cast<uint64_t>(pb.bucketIdx + 1) ^ (nonOp(pb.bucketIdx) << 32) ^ (static_cast<uint64_t>(pb.faces.size()) << 16));
                            sig = rtxHashMix64(sig, bucketDispHash(pb.bucketIdx));
                            uint64_t fXor = 0ull;
                            for (int f : pb.faces) fXor ^= rtxHashMix64(static_cast<uint64_t>(f), 0x9e3779b97f4a7c15ULL);
                            sig = rtxHashMix64(sig, fXor);
                        }
                    }
                    return sig;
                };
                auto appendCachedDyn = [&](const RtxCachedDynGeom& c, const MDagPath& dp, unsigned long long key, uint32_t gSlot,
                                           reatoon_rtx::RtxGeometryGroup& dstGrp, RtxDynMeshBinding& outBind) -> bool {
                    if (c.vertices.empty()) return false;
                    const uint32_t vBase = static_cast<uint32_t>(dstGrp.vertices.size());
                    const uint32_t objHi = (registerRtxLightLinkObj(dp) << 16u);
                    dstGrp.vertices.insert(dstGrp.vertices.end(), c.vertices.begin(), c.vertices.end());
                    if (!c.opaqueIndices.empty()) {
                        const size_t off = dstGrp.opaqueIndices.size();
                        dstGrp.opaqueIndices.resize(off + c.opaqueIndices.size());
                        for (size_t ii = 0; ii < c.opaqueIndices.size(); ++ii) dstGrp.opaqueIndices[off + ii] = vBase + c.opaqueIndices[ii];
                        dstGrp.opaqueTriMats.reserve(dstGrp.opaqueTriMats.size() + c.opaqueTriMats.size());
                        for (uint32_t lm : c.opaqueTriMats) dstGrp.opaqueTriMats.push_back(objHi | (lm & 0xFFFFu));
                    }
                    if (!c.nonOpaqueIndices.empty()) {
                        const size_t off = dstGrp.nonOpaqueIndices.size();
                        dstGrp.nonOpaqueIndices.resize(off + c.nonOpaqueIndices.size());
                        for (size_t ii = 0; ii < c.nonOpaqueIndices.size(); ++ii) dstGrp.nonOpaqueIndices[off + ii] = vBase + c.nonOpaqueIndices[ii];
                        dstGrp.nonOpaqueTriMats.reserve(dstGrp.nonOpaqueTriMats.size() + c.nonOpaqueTriMats.size());
                        for (uint32_t lm : c.nonOpaqueTriMats) dstGrp.nonOpaqueTriMats.push_back(objHi | (lm & 0xFFFFu));
                    }
                    outBind.key = key;
                    outBind.dagPath = dp;
                    outBind.numPts = c.numPts;
                    outBind.numPolys = c.numPolys;
                    outBind.groupSlot = gSlot;
                    outBind.localVertOffset = vBase;
                    outBind.vertCount = static_cast<uint32_t>(c.vertices.size());
                    outBind.lastPoseHash = c.poseHash;
                    outBind.lastUvHash = c.uvHash;
                    outBind.rawNormMode = c.rawNormMode;
                    outBind.rawNormCount = c.rawNormCount;
                    outBind.isSmoothMesh = c.isSmoothMesh;
                    outBind.smoothSig = c.smoothSig;
                    outBind.uvSet0 = c.uvSet0;
                    outBind.uvSet1 = c.uvSet1;
                    outBind.cornerVertIds = c.cornerVertIds;
                    outBind.cornerNormIds = c.cornerNormIds;
                    outBind.cornerRawNormIds = c.cornerRawNormIds;
                    outBind.cornerUvIds = c.cornerUvIds;
                    outBind.cornerUv1Ids = c.cornerUv1Ids;
                    outBind.dispMode = c.dispMode;
                    outBind.isDisplacedSubdiv = c.isDisplacedSubdiv;
                    outBind.dispScalar = c.dispScalar;
                    outBind.dispVec = c.dispVec;
                    return true;
                };

                // Sync latest deformed vertices into gRtxDynGeomCache on-demand (zero per-frame drag cost!)
                if (!reuseExistingDyn) {
                    for (const auto& prevB : gRtxDynBindings) {
                        if (!prevB.wasVisible) continue;
                        auto itDC = gRtxDynGeomCache.find(prevB.key);
                        if (itDC != gRtxDynGeomCache.end() &&
                            (itDC->second.poseHash != prevB.lastPoseHash || itDC->second.uvHash != prevB.lastUvHash) &&
                            itDC->second.vertices.size() == prevB.vertCount &&
                            prevB.globalDynVertOffset + prevB.vertCount <= gRtxDynVerts.size()) {
                            itDC->second.poseHash = prevB.lastPoseHash;
                            itDC->second.uvHash = prevB.lastUvHash;
                            std::memcpy(itDC->second.vertices.data(), gRtxDynVerts.data() + prevB.globalDynVertOffset,
                                        static_cast<size_t>(prevB.vertCount) * sizeof(reatoon_rtx::RtxVertex));
                        }
                    }
                }
                for (const auto& prevB : gRtxOverlayDynBindings) {
                    if (!prevB.wasVisible) continue;
                    auto itDC = gRtxDynGeomCache.find(prevB.key);
                    if (itDC != gRtxDynGeomCache.end() &&
                        (itDC->second.poseHash != prevB.lastPoseHash || itDC->second.uvHash != prevB.lastUvHash) &&
                        itDC->second.vertices.size() == prevB.vertCount &&
                        prevB.globalDynVertOffset + prevB.vertCount <= gRtxOverlayDynVerts.size()) {
                        itDC->second.poseHash = prevB.lastPoseHash;
                        itDC->second.uvHash = prevB.lastUvHash;
                        std::memcpy(itDC->second.vertices.data(), gRtxOverlayDynVerts.data() + prevB.globalDynVertOffset,
                                    static_cast<size_t>(prevB.vertCount) * sizeof(reatoon_rtx::RtxVertex));
                    }
                }

                for (auto& kv : gActiveMeshMap) {
                    const bool isStillBaseStatic = (gRtxBaseStaticMeshes.count(kv.first) > 0) && (retiredStaticKeys.count(kv.first) == 0);
                    if (isStillBaseStatic) continue;

                    const bool isBaseDyn = (gRtxBaseDynKeys.count(kv.first) > 0);
                    if (reuseExistingDyn && isBaseDyn) continue;

                    auto& entry = kv.second;
                    if (isLegacyMeshLightPath(entry.dagPath)) continue;
                    if (hiddenMeshLightSrcKeys.count(kv.first) > 0) continue;
                    bool v = false, pv = false, cs = false;
                    readVisFlagsCached(entry, v, pv, cs);
                    if (!v || (!pv && !cs)) continue;

                    if (gRtxRigidAnimKeys.count(kv.first) > 0) continue;
                    bool isOvDyn = (gRtxOverlayDynKeys.count(kv.first) > 0);
                    bool isDyn = (!isOvDyn) && (gRtxDynamicMeshKeys.count(kv.first) > 0);
                    if (!isOvDyn && !isDyn && isMeshAutoDeforming(entry.dagPath)) {
                        if (reuseExistingDyn) {
                            gRtxOverlayDynKeys.insert(kv.first);
                            isOvDyn = true;
                        } else {
                            gRtxDynamicMeshKeys.insert(kv.first);
                            isDyn = true;
                        }
                    }

                    uint32_t gSlot = 0u;
                    reatoon_rtx::RtxGeometryGroup* dstGrp = nullptr;
                    if (pv && cs) { gSlot = 0u; dstGrp = isDyn ? &dynBoth : &ovBoth; }
                    else if (!pv && cs) { gSlot = 1u; dstGrp = isDyn ? &dynShadow : &ovShadow; }
                    else if (pv && !cs) { gSlot = 2u; dstGrp = isDyn ? &dynPrimary : &ovPrimary; }
                    if (!dstGrp) continue;

                    uint32_t np = 0, nf = 0;
                    uint64_t pHash = computeMeshPoseHash(entry.dagPath, np, nf);
                    if (isDyn || isOvDyn) {
                        uint64_t matSig = computeEntryMatSig(entry, mats);
                        RtxDynMeshBinding bind;
                        auto itDC = gRtxDynGeomCache.find(kv.first);
                        if (itDC != gRtxDynGeomCache.end() && itDC->second.poseHash == pHash && itDC->second.matSig == matSig) {
                            if (appendCachedDyn(itDC->second, entry.dagPath, kv.first, gSlot, *dstGrp, bind)) {
                                if (isDyn) {
                                    nextBaseDynKeys.insert(kv.first);
                                    if (bind.vertCount > 0) nextDynBindings.push_back(std::move(bind));
                                } else {
                                    if (bind.vertCount > 0) nextOvDynBindings.push_back(std::move(bind));
                                }
                            }
                        } else {
                            reatoon_rtx::RtxGeometryGroup tmpGrp;
                            RtxDynMeshBinding tmpBind;
                            tmpBind.key = kv.first;
                            tmpBind.groupSlot = gSlot;
                            tmpBind.lastPoseHash = pHash;
                            if (extractMeshToRtxGroup(
                                    entry.dagPath,
                                    entry.fullBucket,
                                    entry.partialBuckets.empty() ? nullptr : &entry.partialBuckets,
                                    mats,
                                    tmpGrp,
                                    &tmpBind)) {
                                RtxCachedDynGeom& dstC = gRtxDynGeomCache[kv.first];
                                dstC.poseHash = pHash;
                                dstC.uvHash = tmpBind.lastUvHash;
                                dstC.matSig = matSig;
                                dstC.numPts = tmpBind.numPts;
                                dstC.numPolys = tmpBind.numPolys;
                                dstC.rawNormMode = tmpBind.rawNormMode;
                                dstC.rawNormCount = tmpBind.rawNormCount;
                                dstC.isSmoothMesh = tmpBind.isSmoothMesh;
                                dstC.smoothSig = tmpBind.smoothSig;
                                dstC.uvSet0 = tmpBind.uvSet0;
                                dstC.uvSet1 = tmpBind.uvSet1;
                                dstC.vertices = std::move(tmpGrp.vertices);
                                dstC.opaqueIndices = std::move(tmpGrp.opaqueIndices);
                                dstC.opaqueTriMats = std::move(tmpGrp.opaqueTriMats);
                                dstC.nonOpaqueIndices = std::move(tmpGrp.nonOpaqueIndices);
                                dstC.nonOpaqueTriMats = std::move(tmpGrp.nonOpaqueTriMats);
                                dstC.cornerVertIds = std::move(tmpBind.cornerVertIds);
                                dstC.cornerNormIds = std::move(tmpBind.cornerNormIds);
                                dstC.cornerRawNormIds = std::move(tmpBind.cornerRawNormIds);
                                dstC.cornerUvIds = std::move(tmpBind.cornerUvIds);
                                dstC.cornerUv1Ids = std::move(tmpBind.cornerUv1Ids);
                                dstC.dispMode = tmpBind.dispMode;
                                dstC.isDisplacedSubdiv = tmpBind.isDisplacedSubdiv;
                                dstC.dispScalar = std::move(tmpBind.dispScalar);
                                dstC.dispVec = std::move(tmpBind.dispVec);
                                if (appendCachedDyn(dstC, entry.dagPath, kv.first, gSlot, *dstGrp, bind)) {
                                    if (isDyn) {
                                        nextBaseDynKeys.insert(kv.first);
                                        if (bind.vertCount > 0) nextDynBindings.push_back(std::move(bind));
                                    } else {
                                        if (bind.vertCount > 0) nextOvDynBindings.push_back(std::move(bind));
                                    }
                                }
                            }
                        }
                    } else {
                        if (extractMeshToRtxGroup(
                                entry.dagPath,
                                entry.fullBucket,
                                entry.partialBuckets.empty() ? nullptr : &entry.partialBuckets,
                                mats,
                                *dstGrp,
                                nullptr,
                                nullptr,
                                registerRtxLightLinkObj(entry.dagPath))) {
                            nextOverlayPoses[kv.first] = pHash;
                        }
                    }
                }

                std::vector<reatoon_rtx::RtxInstanceDesc> liveInsts;
                uint64_t curInstHash = 0ull;
                bool unknownProto = false;
                collectLiveInstances(liveInsts, curInstHash, unknownProto);
                // If Isolate Select / Hide retired EVERY base static mesh and left zero dynamic/overlay/instance geometry,
                // fall through to full upload so visibleArnoldMeshes==0 disables RTX cleanly on this exact frame!
                const bool allStaticRetired = (retiredStaticKeys.size() >= gRtxBaseStaticMeshes.size());
                bool hasAnyVisibleReuseDyn = false;
                if (reuseExistingDyn) {
                    for (const auto& b : gRtxDynBindings) {
                        if (b.wasVisible) {
                            hasAnyVisibleReuseDyn = true;
                            break;
                        }
                    }
                }
                const bool hasAnyDynNow = reuseExistingDyn
                    ? hasAnyVisibleReuseDyn
                    : (!dynBoth.vertices.empty() || !dynShadow.vertices.empty() || !dynPrimary.vertices.empty());
                const bool hasAnyOvNow = (!ovBoth.vertices.empty() || !ovShadow.vertices.empty() || !ovPrimary.vertices.empty());
                const bool emptyRtxAfterRetire = allStaticRetired && !hasAnyDynNow && !hasAnyOvNow && liveInsts.empty();
                auto tDynExtract = std::chrono::steady_clock::now();
                if (!unknownProto && !emptyRtxAfterRetire) gRtxAsync.waitIdle();
                if (!unknownProto && !emptyRtxAfterRetire && gRtxEngine.updateDynamicAndOverlay(
                        dynBoth, dynShadow, dynPrimary,
                        ovBoth, ovShadow, ovPrimary,
                        retiredStaticVertRanges,
                        mats, texs, triMatPatches, liveInsts,
                        reuseExistingDyn)) {
                    for (unsigned long long rk : retiredStaticKeys) {
                        gRtxBaseStaticMeshes.erase(rk);
                        gRtxStaticPoseHashes.erase(rk);
                        gRtxStaticQuickHashes.erase(rk);
                    }
                    for (const auto& pb : patchedBuckets) {
                        auto itS = gRtxBaseStaticMeshes.find(pb.first);
                        if (itS != gRtxBaseStaticMeshes.end()) itS->second.fullBucket = pb.second;
                    }
                    if (!reuseExistingDyn) {
                        uint32_t dynSlotOff[3] = {
                            0u,
                            static_cast<uint32_t>(dynBoth.vertices.size()),
                            static_cast<uint32_t>(dynBoth.vertices.size() + dynShadow.vertices.size())
                        };
                        std::vector<reatoon_rtx::RtxVertex> nextDynVerts;
                        nextDynVerts.reserve(dynBoth.vertices.size() + dynShadow.vertices.size() + dynPrimary.vertices.size());
                        nextDynVerts.insert(nextDynVerts.end(), dynBoth.vertices.begin(), dynBoth.vertices.end());
                        nextDynVerts.insert(nextDynVerts.end(), dynShadow.vertices.begin(), dynShadow.vertices.end());
                        nextDynVerts.insert(nextDynVerts.end(), dynPrimary.vertices.begin(), dynPrimary.vertices.end());
                        for (auto& b : nextDynBindings) {
                            b.globalDynVertOffset = dynSlotOff[std::min(b.groupSlot, 2u)] + b.localVertOffset;
                        }
                        gRtxDynBindings = std::move(nextDynBindings);
                        gRtxDynVerts = std::move(nextDynVerts);
                        gRtxBaseDynKeys = std::move(nextBaseDynKeys);
                    }
                    // Rebuild contiguous CPU mirror of overlay-dynamic vertices matching RtxEngine overlay order!
                    uint32_t ovSlotOff[3] = {
                        0u,
                        static_cast<uint32_t>(ovBoth.vertices.size()),
                        static_cast<uint32_t>(ovBoth.vertices.size() + ovShadow.vertices.size())
                    };
                    std::vector<reatoon_rtx::RtxVertex> nextOvVerts;
                    nextOvVerts.reserve(ovBoth.vertices.size() + ovShadow.vertices.size() + ovPrimary.vertices.size());
                    nextOvVerts.insert(nextOvVerts.end(), ovBoth.vertices.begin(), ovBoth.vertices.end());
                    nextOvVerts.insert(nextOvVerts.end(), ovShadow.vertices.begin(), ovShadow.vertices.end());
                    nextOvVerts.insert(nextOvVerts.end(), ovPrimary.vertices.begin(), ovPrimary.vertices.end());
                    for (auto& b : nextOvDynBindings) {
                        b.globalDynVertOffset = ovSlotOff[std::min(b.groupSlot, 2u)] + b.localVertOffset;
                    }
                    gRtxOverlayDynBindings = std::move(nextOvDynBindings);
                    gRtxOverlayDynVerts = std::move(nextOvVerts);
                    gRtxOverlayPoseHashes = std::move(nextOverlayPoses);
                    refreshRtxBoundDynFlags();

                    auto tDynUpload = std::chrono::steady_clock::now();
                    auto ms = [](auto a, auto b) { return std::chrono::duration<double, std::milli>(b - a).count(); };
                    size_t dynTris = dynBoth.opaqueTriMats.size() + dynBoth.nonOpaqueTriMats.size()
                                   + dynShadow.opaqueTriMats.size() + dynShadow.nonOpaqueTriMats.size()
                                   + dynPrimary.opaqueTriMats.size() + dynPrimary.nonOpaqueTriMats.size();
                    size_t ovTris = ovBoth.opaqueTriMats.size() + ovBoth.nonOpaqueTriMats.size()
                                  + ovShadow.opaqueTriMats.size() + ovShadow.nonOpaqueTriMats.size()
                                  + ovPrimary.opaqueTriMats.size() + ovPrimary.nonOpaqueTriMats.size();
                    std::ostringstream oss;
                    oss << (reuseExistingDyn ? "OV_DYN_FAST extract=" : "DYN_OVERLAY extract=")
                        << static_cast<int>(ms(tSky, tDynExtract))
                        << "ms gpuUpload+BVH=" << static_cast<int>(ms(tDynExtract, tDynUpload))
                        << "ms dynTris=" << dynTris
                        << " ovTris=" << ovTris
                        << " retiredStatic=" << retiredStaticKeys.size();
                    gRtxPerfLog = oss.str();
                    gRtxUploadedRev = gBucketRevision;
                    gRtxUploadedGeomGen = gSceneGeomGeneration;
                    gRtxUploadedVisHash = visHash;
                    gRtxUploadedHasIso = hasIsoFilter;
                    gRtxUploadedMatRev = gMaterialRevision;
                    gRtxUploadedInstHash = curInstHash;
                    gRtxDeformedThisFrame = true;
                    gLastRtxSyncTime = curTimeNow;
                    gLastRtxSyncFrame = gFrameCounter;
                    gLastRtxSyncSelHash = curSelHash;
                    gFrameProf.rtxSyncMs = ms(tStart, tDynUpload);
                    return true;
                }
            }
        }
    }

    reatoon_rtx::RtxSceneUpload upload;
    buildRtxMaterialsAndTextures(upload.materials, upload.textures);
    // Pre-reserve static buffers to avoid repeated std::vector reallocations on large scenes
    if (gActiveMeshMap.size() > 32) {
        size_t estTris = gActiveMeshMap.size() * 1400u;
        upload.groupBoth.vertices.reserve(std::min<size_t>(estTris * 2u, 4000000u));
        upload.groupBoth.opaqueIndices.reserve(std::min<size_t>(estTris * 3u, 6000000u));
        upload.groupBoth.opaqueTriMats.reserve(std::min<size_t>(estTris, 2000000u));
    }

    auto pickGroupSlot = [&](const MDagPath& path, bool isDyn, uint32_t& outSlot) -> reatoon_rtx::RtxGeometryGroup* {
        MStatus st;
        MFnDependencyNode fn(path.node(), &st);
        bool pv = st ? readBoolPlug(fn, "primaryVisibility", true) : true;
        bool cs = st ? readBoolPlug(fn, "castsShadows", true) : true;
        if (pv && cs) { outSlot = 0u; return isDyn ? &upload.dynGroupBoth : &upload.groupBoth; }
        if (!pv && cs) { outSlot = 1u; return isDyn ? &upload.dynGroupShadowOnly : &upload.groupShadowOnly; }
        if (pv && !cs) { outSlot = 2u; return isDyn ? &upload.dynGroupPrimaryOnly : &upload.groupPrimaryOnly; }
        return nullptr;
    };

    gRtxStaticPoseHashes.clear();
    gRtxStaticQuickHashes.clear();
    gRtxDynBindings.clear();
    gRtxDynVerts.clear();
    gRtxOverlayDynBindings.clear();
    gRtxOverlayDynVerts.clear();
    for (unsigned long long ok : gRtxOverlayDynKeys) {
        gRtxDynamicMeshKeys.insert(ok);
    }
    gRtxOverlayDynKeys.clear();
    gRtxBaseStaticMeshes.clear();
    gRtxBaseDynKeys.clear();
    gRtxOverlayPoseHashes.clear();
    gRtxLiveRigidMeshes.clear();
    gRtxLiveMeshLights.clear();
    gRtxRigidAnimKeys.clear();
    resetRtxLightLinkObjs();
    gRtxHasBaseLayout = false;
    gArnoldOptsResolved = false;
    gArnoldOptsHandle = MObjectHandle();

    // 3. Extract all visible & isolated meshes (auto-splitting Static vs Rigid TLAS Instance vs Truly Deforming!)
    std::unordered_set<unsigned long long> visited;
    size_t visibleArnoldMeshes = 0;
    const MMatrix kIdentityMtx;
    for (const auto& kv : gActiveMeshMap) {
        const auto& entry = kv.second;
        if (hasIsoFilter && !isPathInIsoKeys(entry.dagPath, isoKeys)) continue;
        if (isLegacyMeshLightPath(entry.dagPath)) continue;
        if (hiddenMeshLightSrcKeys.count(kv.first) > 0) continue;

        int motionClass = (gRtxDynamicMeshKeys.count(kv.first) > 0) ? 2 : classifyMeshMotion(entry.dagPath);
        if (motionClass == 1) {
            // Rigid transform/joint/visibility animated mesh -> single local-space prototype BLAS + 0.1ms TLAS matrix/mask update!
            // Extract even if currently hidden on this frame so animated visibility toggles NEVER trigger OVERLAY rebuilds!
            reatoon_rtx::RtxInstanceMesh im;
            const uint32_t objId = registerRtxLightLinkObj(entry.dagPath);
            if (extractMeshToRtxGroup(
                    entry.dagPath,
                    entry.fullBucket,
                    entry.partialBuckets.empty() ? nullptr : &entry.partialBuckets,
                    upload.materials,
                    im.geom,
                    nullptr,
                    &kIdentityMtx,
                    objId) &&
                (!im.geom.opaqueIndices.empty() || !im.geom.nonOpaqueIndices.empty())) {
                uint32_t imIdx = static_cast<uint32_t>(upload.instanceMeshes.size());
                upload.instanceMeshes.push_back(std::move(im));
                RtxLiveRigidMesh rm;
                rm.key = kv.first;
                rm.dagPath = entry.dagPath;
                rm.instMeshIdx = imIdx;
                rm.overrideMatIdx = -1;
                gRtxLiveRigidMeshes.push_back(std::move(rm));
                gRtxRigidAnimKeys.insert(kv.first);
                visited.insert(kv.first);
                ++visibleArnoldMeshes;
            }
            continue;
        }

        if (!isDagPathShadedVisible(entry.dagPath, isEntryVolumeMesh(entry))) continue;
        visited.insert(kv.first);

        bool isDyn = (motionClass == 2);
        if (isDyn) {
            gRtxDynamicMeshKeys.insert(kv.first);
        }

        uint32_t gSlot = 0u;
        auto* grp = pickGroupSlot(entry.dagPath, isDyn, gSlot);
        if (!grp) continue;

        uint32_t pPts = 0, pPolys = 0;
        uint64_t pHash = computeMeshPoseHash(entry.dagPath, pPts, pPolys);
        auto matNonOpaqueBit = [&](int bIdx) -> uint64_t {
            if (bIdx < 0 || static_cast<size_t>(bIdx) >= upload.materials.size()) return 0ull;
            const auto& m = upload.materials[bIdx];
            return ((m.opacity < 0.995f) || (m.opacityTexIdx >= 0)) ? 1ull : 0ull;
        };
        uint64_t matSig = rtxHashMix64(
            static_cast<uint64_t>(static_cast<uint32_t>(entry.fullBucket + 1)),
            matNonOpaqueBit(entry.fullBucket)
        );
        matSig = rtxHashMix64(matSig, bucketDispHash(entry.fullBucket));
        if (entry.fullBucket < 0) {
            for (const auto& pb : entry.partialBuckets) {
                matSig = rtxHashMix64(matSig, static_cast<uint64_t>(pb.bucketIdx + 1) ^ (matNonOpaqueBit(pb.bucketIdx) << 32) ^ (static_cast<uint64_t>(pb.faces.size()) << 16));
                matSig = rtxHashMix64(matSig, bucketDispHash(pb.bucketIdx));
                uint64_t fXor = 0ull;
                for (int f : pb.faces) {
                    fXor ^= rtxHashMix64(static_cast<uint64_t>(f), 0x9e3779b97f4a7c15ULL);
                }
                matSig = rtxHashMix64(matSig, fXor);
            }
        }
        if (isDyn) {
            auto appendDynC = [&](const RtxCachedDynGeom& c, RtxDynMeshBinding& outBind) -> bool {
                if (c.vertices.empty()) return false;
                const uint32_t vBase = static_cast<uint32_t>(grp->vertices.size());
                const uint32_t objHi = (registerRtxLightLinkObj(entry.dagPath) << 16u);
                grp->vertices.insert(grp->vertices.end(), c.vertices.begin(), c.vertices.end());
                if (!c.opaqueIndices.empty()) {
                    const size_t off = grp->opaqueIndices.size();
                    grp->opaqueIndices.resize(off + c.opaqueIndices.size());
                    for (size_t ii = 0; ii < c.opaqueIndices.size(); ++ii) grp->opaqueIndices[off + ii] = vBase + c.opaqueIndices[ii];
                    grp->opaqueTriMats.reserve(grp->opaqueTriMats.size() + c.opaqueTriMats.size());
                    for (uint32_t lm : c.opaqueTriMats) grp->opaqueTriMats.push_back(objHi | (lm & 0xFFFFu));
                }
                if (!c.nonOpaqueIndices.empty()) {
                    const size_t off = grp->nonOpaqueIndices.size();
                    grp->nonOpaqueIndices.resize(off + c.nonOpaqueIndices.size());
                    for (size_t ii = 0; ii < c.nonOpaqueIndices.size(); ++ii) grp->nonOpaqueIndices[off + ii] = vBase + c.nonOpaqueIndices[ii];
                    grp->nonOpaqueTriMats.reserve(grp->nonOpaqueTriMats.size() + c.nonOpaqueTriMats.size());
                    for (uint32_t lm : c.nonOpaqueTriMats) grp->nonOpaqueTriMats.push_back(objHi | (lm & 0xFFFFu));
                }
                outBind.key = kv.first;
                outBind.dagPath = entry.dagPath;
                outBind.numPts = c.numPts;
                outBind.numPolys = c.numPolys;
                outBind.groupSlot = gSlot;
                outBind.localVertOffset = vBase;
                outBind.vertCount = static_cast<uint32_t>(c.vertices.size());
                outBind.lastPoseHash = c.poseHash;
                outBind.lastUvHash = c.uvHash;
                outBind.rawNormMode = c.rawNormMode;
                outBind.rawNormCount = c.rawNormCount;
                outBind.isSmoothMesh = c.isSmoothMesh;
                outBind.smoothSig = c.smoothSig;
                outBind.uvSet0 = c.uvSet0;
                outBind.uvSet1 = c.uvSet1;
                outBind.cornerVertIds = c.cornerVertIds;
                outBind.cornerNormIds = c.cornerNormIds;
                outBind.cornerRawNormIds = c.cornerRawNormIds;
                outBind.cornerUvIds = c.cornerUvIds;
                outBind.cornerUv1Ids = c.cornerUv1Ids;
                outBind.dispMode = c.dispMode;
                outBind.isDisplacedSubdiv = c.isDisplacedSubdiv;
                outBind.dispScalar = c.dispScalar;
                outBind.dispVec = c.dispVec;
                return true;
            };
            RtxDynMeshBinding bind;
            auto itDC = gRtxDynGeomCache.find(kv.first);
            if (itDC != gRtxDynGeomCache.end() && itDC->second.poseHash == pHash && itDC->second.matSig == matSig) {
                if (appendDynC(itDC->second, bind)) {
                    ++visibleArnoldMeshes;
                    gRtxBaseDynKeys.insert(kv.first);
                    if (bind.vertCount > 0) gRtxDynBindings.push_back(std::move(bind));
                }
            } else {
                reatoon_rtx::RtxGeometryGroup tmpGrp;
                RtxDynMeshBinding tmpBind;
                tmpBind.key = kv.first;
                tmpBind.groupSlot = gSlot;
                tmpBind.lastPoseHash = pHash;
                if (extractMeshToRtxGroup(
                        entry.dagPath,
                        entry.fullBucket,
                        entry.partialBuckets.empty() ? nullptr : &entry.partialBuckets,
                        upload.materials,
                        tmpGrp,
                        &tmpBind)) {
                    RtxCachedDynGeom& dstC = gRtxDynGeomCache[kv.first];
                    dstC.poseHash = pHash;
                    dstC.uvHash = tmpBind.lastUvHash;
                    dstC.matSig = matSig;
                    dstC.numPts = tmpBind.numPts;
                    dstC.numPolys = tmpBind.numPolys;
                    dstC.rawNormMode = tmpBind.rawNormMode;
                    dstC.rawNormCount = tmpBind.rawNormCount;
                    dstC.isSmoothMesh = tmpBind.isSmoothMesh;
                    dstC.smoothSig = tmpBind.smoothSig;
                    dstC.uvSet0 = tmpBind.uvSet0;
                    dstC.uvSet1 = tmpBind.uvSet1;
                    dstC.vertices = std::move(tmpGrp.vertices);
                    dstC.opaqueIndices = std::move(tmpGrp.opaqueIndices);
                    dstC.opaqueTriMats = std::move(tmpGrp.opaqueTriMats);
                    dstC.nonOpaqueIndices = std::move(tmpGrp.nonOpaqueIndices);
                    dstC.nonOpaqueTriMats = std::move(tmpGrp.nonOpaqueTriMats);
                    dstC.cornerVertIds = std::move(tmpBind.cornerVertIds);
                    dstC.cornerNormIds = std::move(tmpBind.cornerNormIds);
                    dstC.cornerRawNormIds = std::move(tmpBind.cornerRawNormIds);
                    dstC.cornerUvIds = std::move(tmpBind.cornerUvIds);
                    dstC.cornerUv1Ids = std::move(tmpBind.cornerUv1Ids);
                    dstC.dispMode = tmpBind.dispMode;
                    dstC.isDisplacedSubdiv = tmpBind.isDisplacedSubdiv;
                    dstC.dispScalar = std::move(tmpBind.dispScalar);
                    dstC.dispVec = std::move(tmpBind.dispVec);
                    if (appendDynC(dstC, bind)) {
                        ++visibleArnoldMeshes;
                        gRtxBaseDynKeys.insert(kv.first);
                        if (bind.vertCount > 0) gRtxDynBindings.push_back(std::move(bind));
                    }
                }
            }
        } else {
            auto appendCached = [&](const RtxCachedMeshGeom& c) {
                if (c.vertices.empty()) return false;
                const uint32_t vBase = static_cast<uint32_t>(grp->vertices.size());
                const uint32_t localOpStart = static_cast<uint32_t>(grp->opaqueTriMats.size());
                const uint32_t localNonOpStart = static_cast<uint32_t>(grp->nonOpaqueTriMats.size());
                const uint32_t objId = registerRtxLightLinkObj(entry.dagPath);
                const uint32_t objHi = (objId << 16u);
                grp->vertices.insert(grp->vertices.end(), c.vertices.begin(), c.vertices.end());
                if (!c.opaqueIndices.empty()) {
                    const size_t dstOff = grp->opaqueIndices.size();
                    grp->opaqueIndices.resize(dstOff + c.opaqueIndices.size());
                    for (size_t ii = 0; ii < c.opaqueIndices.size(); ++ii) {
                        grp->opaqueIndices[dstOff + ii] = vBase + c.opaqueIndices[ii];
                    }
                    grp->opaqueTriMats.reserve(grp->opaqueTriMats.size() + c.opaqueTriMats.size());
                    for (uint32_t lm : c.opaqueTriMats) grp->opaqueTriMats.push_back(objHi | (lm & 0xFFFFu));
                }
                if (!c.nonOpaqueIndices.empty()) {
                    const size_t dstOff = grp->nonOpaqueIndices.size();
                    grp->nonOpaqueIndices.resize(dstOff + c.nonOpaqueIndices.size());
                    for (size_t ii = 0; ii < c.nonOpaqueIndices.size(); ++ii) {
                        grp->nonOpaqueIndices[dstOff + ii] = vBase + c.nonOpaqueIndices[ii];
                    }
                    grp->nonOpaqueTriMats.reserve(grp->nonOpaqueTriMats.size() + c.nonOpaqueTriMats.size());
                    for (uint32_t lm : c.nonOpaqueTriMats) grp->nonOpaqueTriMats.push_back(objHi | (lm & 0xFFFFu));
                }
                RtxBaseStaticRecord rec;
                rec.key = kv.first;
                rec.groupSlot = gSlot;
                rec.fullBucket = entry.fullBucket;
                rec.isPartial = (entry.fullBucket < 0) || (!c.opaqueTriMats.empty() && !c.nonOpaqueTriMats.empty());
                rec.opaque = !c.opaqueTriMats.empty();
                rec.localTriStart = rec.opaque ? localOpStart : localNonOpStart;
                rec.triCount = static_cast<uint32_t>(rec.opaque ? c.opaqueTriMats.size() : c.nonOpaqueTriMats.size());
                rec.localVertStart = vBase;
                rec.vertCount = static_cast<uint32_t>(c.vertices.size());
                rec.poseHash = pHash;
                rec.uvHash = c.uvHash;
                bool rv = false, rpv = false, rcs = false;
                readVisFlags(entry.dagPath, rv, rpv, rcs);
                rec.visBits = static_cast<uint8_t>((rv ? 1u : 0u) | (rpv ? 2u : 0u) | (rcs ? 4u : 0u));
                rec.objId = objId;
                gRtxBaseStaticMeshes[kv.first] = rec;
                return true;
            };
            auto itC = gRtxMeshGeomCache.find(kv.first);
            if (itC != gRtxMeshGeomCache.end() && itC->second.poseHash == pHash && itC->second.matSig == matSig) {
                if (appendCached(itC->second)) {
                    ++visibleArnoldMeshes;
                    gRtxStaticPoseHashes[kv.first] = pHash;
                    gRtxStaticQuickHashes[kv.first] = computeMeshQuickHash(entry.dagPath);
                }
            } else {
                // Cap static CPU geometry cache at ~4M verts (~160MB) so 13M+ tri mega-scenes never hoard GBs of duplicate RAM!
                size_t totalCachedVerts = 0;
                for (const auto& ck : gRtxMeshGeomCache) totalCachedVerts += ck.second.vertices.size();
                reatoon_rtx::RtxGeometryGroup tmpGrp;
                RtxDynMeshBinding uvBind;
                if (extractMeshToRtxGroup(
                        entry.dagPath,
                        entry.fullBucket,
                        entry.partialBuckets.empty() ? nullptr : &entry.partialBuckets,
                        upload.materials,
                        tmpGrp,
                        &uvBind)) {
                    RtxCachedMeshGeom localC;
                    localC.poseHash = pHash;
                    localC.uvHash = uvBind.lastUvHash;
                    localC.matSig = matSig;
                    localC.uvSet0 = std::move(uvBind.uvSet0);
                    localC.uvSet1 = std::move(uvBind.uvSet1);
                    localC.vertices = std::move(tmpGrp.vertices);
                    localC.opaqueIndices = std::move(tmpGrp.opaqueIndices);
                    localC.opaqueTriMats = std::move(tmpGrp.opaqueTriMats);
                    localC.nonOpaqueIndices = std::move(tmpGrp.nonOpaqueIndices);
                    localC.nonOpaqueTriMats = std::move(tmpGrp.nonOpaqueTriMats);
                    localC.cornerUvIds = std::move(uvBind.cornerUvIds);
                    localC.cornerUv1Ids = std::move(uvBind.cornerUv1Ids);
                    if (appendCached(localC)) {
                        ++visibleArnoldMeshes;
                        gRtxStaticPoseHashes[kv.first] = pHash;
                        gRtxStaticQuickHashes[kv.first] = computeMeshQuickHash(entry.dagPath);
                    }
                    if (totalCachedVerts + localC.vertices.size() <= 4000000u) {
                        gRtxMeshGeomCache[kv.first] = std::move(localC);
                    } else {
                        gRtxMeshGeomCache.erase(kv.first);
                    }
                }
            }
        }
    }
    if (gRtxMeshGeomCache.size() > gActiveMeshMap.size() + 64) {
        for (auto it = gRtxMeshGeomCache.begin(); it != gRtxMeshGeomCache.end(); ) {
            if (gActiveMeshMap.find(it->first) == gActiveMeshMap.end()) it = gRtxMeshGeomCache.erase(it);
            else ++it;
        }
    }

    // 4. Also extract visible & isolated non-Arnold meshes (lambert/blinn/surfaceShader) for GI/reflections/shadows
    if (!gHasNonToonObjects && gVolFogResolved.mode != 0u && gActiveMeshMap.empty()) {
        // Plain Maya Lambert/Blinn scene with volumetric fog active: populate all visible meshes as volumetric blockers
        MStatus mItSt;
        MItDag mIt(MItDag::kDepthFirst, MFn::kMesh, &mItSt);
        if (mItSt) {
            int blockerMat = static_cast<int>(upload.materials.size());
            reatoon_rtx::RtxMaterial m = {};
            m.baseColor[0] = m.baseColor[1] = m.baseColor[2] = 0.5f;
            m.baseWeight = 0.8f;
            m.specIOR = 1.5f;
            m.opacity = 1.0f;
            m.baseTexIdx = m.pbrTexIdx = m.opacityTexIdx = m.normalTexIdx = m.emissionTexIdx = m.detailTexIdx = m.sssTexIdx = m.transTexIdx = m.coatTexIdx = m.transProjLayer = -1;
            m.flags = 0u;
            upload.materials.push_back(m);
            for (; !mIt.isDone(); mIt.next()) {
                MDagPath dp;
                if (!mIt.getPath(dp) || !dp.isValid()) continue;
                MFnDagNode fnD(dp, &mItSt);
                if (!mItSt || fnD.isIntermediateObject()) continue;
                if (!isDagPathShadedVisible(dp)) continue;
                if (isLegacyMeshLightPath(dp)) continue;
                if (hasIsoFilter && !isPathInIsoKeys(dp, isoKeys)) continue;
                unsigned long long k = dagPathKey(dp);
                if (hiddenMeshLightSrcKeys.count(k) > 0) continue;
                if (visited.count(k)) continue;
                bool isDyn = (gRtxDynamicMeshKeys.count(k) > 0) || isMeshAutoDeforming(dp);
                if (isDyn) gRtxDynamicMeshKeys.insert(k);
                uint32_t gSlot = 0u;
                auto* grp = pickGroupSlot(dp, isDyn, gSlot);
                if (!grp) continue;
                uint32_t pPts = 0, pPolys = 0;
                uint64_t pHash = computeMeshPoseHash(dp, pPts, pPolys);
                RtxDynMeshBinding dynBind;
                dynBind.key = k;
                dynBind.dagPath = dp;
                dynBind.groupSlot = gSlot;
                dynBind.lastPoseHash = pHash;
                RtxDynMeshBinding* bindPtr = isDyn ? &dynBind : nullptr;
                if (extractMeshToRtxGroup(dp, blockerMat, nullptr, upload.materials, *grp, bindPtr)) {
                    visited.insert(k);
                    if (isDyn && dynBind.vertCount > 0) {
                        gRtxDynBindings.push_back(std::move(dynBind));
                    } else if (!isDyn) {
                        gRtxStaticPoseHashes[k] = pHash;
                        gRtxStaticQuickHashes[k] = computeMeshQuickHash(dp);
                    }
                }
            }
        }
    }
    if (gHasNonToonObjects) {
        std::unordered_map<std::string, int> nonArnoldMatCache;
        for (unsigned i = 0; i < gNonToonObjects.length(); ++i) {
            MDagPath dp;
            if (!gNonToonObjects.getDagPath(i, dp) || !isDagPathShadedVisible(dp)) continue;
            if (isLegacyMeshLightPath(dp)) continue;
            if (hasIsoFilter && !isPathInIsoKeys(dp, isoKeys)) continue;
            unsigned long long k = dagPathKey(dp);
            if (hiddenMeshLightSrcKeys.count(k) > 0) continue;
            if (visited.count(k)) continue;

            bool isDyn = false; // Keep non-Arnold/unassigned meshes static so they never poison FAST_BASE!
            uint32_t gSlot = 0u;
            auto* grp = pickGroupSlot(dp, isDyn, gSlot);
            if (!grp) continue;

            // Inspect first connected shader on this non-Arnold mesh for albedo/transparency/emission
            int matIdx = -1;
            MStatus st;
            MFnMesh fnMesh(dp, &st);
            if (st) {
                MObjectArray shaders;
                MIntArray polyShaderIdx;
                const int nP = fnMesh.numPolygons(&st);
                if (st && nP > 0 && getMeshConnectedShadersFast(dp, nP, shaders, polyShaderIdx, false) && shaders.length() > 0) {
                    MFnDependencyNode fnSg(shaders[0], &st);
                    if (st) {
                        std::string sgKey = fnSg.name().asChar();
                        auto it = nonArnoldMatCache.find(sgKey);
                        if (it != nonArnoldMatCache.end()) {
                            matIdx = it->second;
                        } else {
                            reatoon_rtx::RtxMaterial m = {};
                            m.baseColor[0] = m.baseColor[1] = m.baseColor[2] = 0.5f;
                            m.baseWeight = 0.8f;
                            m.specIOR = 1.5f;
                            m.opacity = 1.0f;
                            m.baseTexIdx = m.pbrTexIdx = m.opacityTexIdx = m.normalTexIdx = m.emissionTexIdx = m.detailTexIdx = m.sssTexIdx = m.transTexIdx = m.coatTexIdx = m.transProjLayer = -1;
                            m.flags = gRtxHandlesAiToon ? 256u : 0u;
                            bool isSurfShd = false;

                            MPlug ssPlug = fnSg.findPlug("surfaceShader", true, &st);
                            MPlugArray conns;
                            if (st && ssPlug.connectedTo(conns, true, false) && conns.length() > 0) {
                                MFnDependencyNode fnMat(conns[0].node(), &st);
                                if (st) {
                                    MString mt = fnMat.typeName();
                                    if (mt == "surfaceShader") {
                                        isSurfShd = true;
                                        m.baseWeight = 0.0f;
                                        m.emissionWeight = 1.0f;
                                        readColorPlug(fnMat, "outColor", m.emissionColor[0], m.emissionColor[1], m.emissionColor[2]);
                                        m.flags |= 8u;
                                    } else {
                                        m.baseWeight = readFloatPlug(fnMat, "diffuse", 0.8f);
                                        readColorPlug(fnMat, "color", m.baseColor[0], m.baseColor[1], m.baseColor[2]);
                                        float tr = 0.0f, tg = 0.0f, tb = 0.0f;
                                        readColorPlug(fnMat, "transparency", tr, tg, tb);
                                        m.opacity = std::clamp(1.0f - (tr + tg + tb) / 3.0f, 0.0f, 1.0f);
                                        float er = 0.0f, eg = 0.0f, eb = 0.0f;
                                        readColorPlug(fnMat, "incandescence", er, eg, eb);
                                        if (er > 1e-4f || eg > 1e-4f || eb > 1e-4f) {
                                            m.emissionWeight = 1.0f;
                                            m.emissionColor[0] = er; m.emissionColor[1] = eg; m.emissionColor[2] = eb;
                                        }
                                    }
                                }
                            }
                            while (gRtxActiveToonData.size() < upload.materials.size()) {
                                gRtxActiveToonData.push_back(reatoon_rtx::RtxToonData{});
                            }
                            reatoon_rtx::RtxToonData ntd = {};
                            ntd.toonMode = isSurfShd ? 3 : 0;
                            ntd.shadowTexIdx = ntd.baseRampTexIdx = ntd.specRampTexIdx = ntd.shadowFacingTexIdx =
                                ntd.highlightFacingTexIdx = ntd.highlightTexIdx = ntd.projTexIdx = -1;
                            ntd.isTransparent = (m.opacity < 0.995f) ? 1 : 0;
                            ntd.indirectDiffuse = 0.0f;
                            ntd.projMatrix[0] = ntd.projMatrix[5] = ntd.projMatrix[10] = ntd.projMatrix[15] = 1.0f;
                            matIdx = static_cast<int>(upload.materials.size());
                            upload.materials.push_back(m);
                            gRtxActiveToonData.push_back(ntd);
                            nonArnoldMatCache[sgKey] = matIdx;
                        }
                    }
                }
            }
            if (matIdx >= 0) {
                int ntMotion = classifyMeshMotion(dp);
                if (ntMotion == 1) {
                    reatoon_rtx::RtxInstanceMesh im;
                    if (extractMeshToRtxGroup(dp, matIdx, nullptr, upload.materials, im.geom, nullptr, &kIdentityMtx, registerRtxLightLinkObj(dp)) &&
                        (!im.geom.opaqueIndices.empty() || !im.geom.nonOpaqueIndices.empty())) {
                        uint32_t imIdx = static_cast<uint32_t>(upload.instanceMeshes.size());
                        upload.instanceMeshes.push_back(std::move(im));
                        RtxLiveRigidMesh rm;
                        rm.key = k;
                        rm.dagPath = dp;
                        rm.instMeshIdx = imIdx;
                        rm.overrideMatIdx = -1;
                        gRtxLiveRigidMeshes.push_back(std::move(rm));
                        gRtxRigidAnimKeys.insert(k);
                        visited.insert(k);
                    }
                } else {
                    const bool ntIsDyn = (ntMotion == 2);
                    if (ntIsDyn) {
                        grp = pickGroupSlot(dp, true, gSlot);
                        gRtxDynamicMeshKeys.insert(k);
                    }
                    uint32_t pPts = 0, pPolys = 0;
                    uint64_t pHash = computeMeshPoseHash(dp, pPts, pPolys);
                    if (ntIsDyn && grp) {
                        RtxDynMeshBinding bind;
                        bind.key = k;
                        bind.dagPath = dp;
                        bind.groupSlot = gSlot;
                        bind.lastPoseHash = pHash;
                        if (extractMeshToRtxGroup(dp, matIdx, nullptr, upload.materials, *grp, &bind, nullptr, registerRtxLightLinkObj(dp)) && bind.vertCount > 0) {
                            gRtxDynBindings.push_back(std::move(bind));
                            gRtxBaseDynKeys.insert(k);
                            visited.insert(k);
                        }
                    } else if (grp) {
                        if (extractMeshToRtxGroup(dp, matIdx, nullptr, upload.materials, *grp, nullptr, nullptr, registerRtxLightLinkObj(dp))) {
                            gRtxStaticPoseHashes[k] = pHash;
                            gRtxStaticQuickHashes[k] = computeMeshQuickHash(dp);
                            visited.insert(k);
                        }
                    }
                }
            }
        }
    }

    // 5. Hardware DXR 1.1 Instanced Proxies (aiStandIn / gpuCache / mayaUsdProxyShape) + MASH Instancers (MFn::kInstancer)!
    gRtxLiveProxies.clear();
    gRtxLiveInstancers.clear();
    std::unordered_map<std::string, uint32_t> proxyAssetToInstMesh;
    std::unordered_map<std::string, int> bucketNameToMatIdx;
    for (size_t i = 0; i < gActiveBuckets.size(); ++i) {
        if (gActiveBuckets[i]) bucketNameToMatIdx[gActiveBuckets[i]->name] = static_cast<int>(i);
    }

    auto ensureProxyAssetUploaded = [&](const std::string& assetKey) -> int32_t {
        auto itFound = proxyAssetToInstMesh.find(assetKey);
        if (itFound != proxyAssetToInstMesh.end()) return static_cast<int32_t>(itFound->second);
        auto itAsset = gRtxActiveProxyAssets.find(assetKey);
        if (itAsset == gRtxActiveProxyAssets.end() || itAsset->second.geom.vertices.empty()) return -1;
        const auto& src = itAsset->second;
        uint32_t matBase = static_cast<uint32_t>(upload.materials.size());
        for (const auto& sm : src.materials) {
            reatoon_rtx::RtxMaterial m = sm;
            m.flags |= 2u; // arnoldOwned -> always visible on primary rays
            upload.materials.push_back(m);
        }
        // Zero-copy borrow of proxy geometry directly from gRtxActiveProxyAssets (saves GBs of RAM on huge proxy scenes!)
        reatoon_rtx::RtxInstanceMesh im;
        im.extGeom = &src.geom;
        im.extMatBase = matBase;
        uint32_t meshIdx = static_cast<uint32_t>(upload.instanceMeshes.size());
        upload.instanceMeshes.push_back(std::move(im));
        proxyAssetToInstMesh[assetKey] = meshIdx;
        return static_cast<int32_t>(meshIdx);
    };

    std::unordered_map<std::string, int> proxyMayaOverrideMatCache;
    auto resolveProxyOverrideMat = [&](const RtxProxyNodeRecord& rec) -> int32_t {
        if (!rec.forceOverrideShader || rec.overrideSgName.empty()) return -1;
        auto itB = bucketNameToMatIdx.find(rec.overrideSgName);
        if (itB != bucketNameToMatIdx.end()) return itB->second;
        auto itC = proxyMayaOverrideMatCache.find(rec.overrideSgName);
        if (itC != proxyMayaOverrideMatCache.end()) return itC->second;

        // Direct fallback extraction when a Maya ShadingEngine is assigned ONLY to a proxy/gpuCache (not to regular meshes)
        MSelectionList sgSel;
        MObject sgObj;
        if (!sgSel.add(utf8ToMString(rec.overrideSgName)) || !sgSel.getDependNode(0, sgObj)) return -1;
        MStatus st;
        MFnDependencyNode fnSg(sgObj, &st);
        if (!st) return -1;
        MPlug ssPlug = fnSg.findPlug("aiSurfaceShader", true, &st);
        MPlugArray conns;
        if (!st || !ssPlug.connectedTo(conns, true, false) || conns.length() == 0) {
            ssPlug = fnSg.findPlug("surfaceShader", true, &st);
            conns.clear();
            if (!st || !ssPlug.connectedTo(conns, true, false) || conns.length() == 0) return -1;
        }
        MFnDependencyNode fnMat(conns[0].node(), &st);
        if (!st) return -1;
        reatoon_rtx::RtxMaterial m = {};
        m.baseColor[0] = m.baseColor[1] = m.baseColor[2] = 0.65f;
        m.baseWeight = 0.85f;
        m.specColor[0] = m.specColor[1] = m.specColor[2] = 1.0f;
        m.specWeight = 0.5f;
        m.specRoughness = 0.25f;
        m.specIOR = 1.5f;
        m.opacity = 1.0f;
        m.baseTexIdx = m.pbrTexIdx = m.opacityTexIdx = m.normalTexIdx = m.emissionTexIdx = m.detailTexIdx = m.sssTexIdx = m.transTexIdx = m.coatTexIdx = m.transProjLayer = -1;
        m.transColor[0] = m.transColor[1] = m.transColor[2] = 1.0f;
        m.sssColor[0] = m.sssColor[1] = m.sssColor[2] = 1.0f;
        m.sssRadius[0] = m.sssRadius[1] = m.sssRadius[2] = 1.0f;
        m.sssScale = 1.0f;
        m.sssType = 1u;
        m.flags = 2u;
        MString mt = fnMat.typeName();
        if (mt == "surfaceShader") {
            m.baseWeight = 0.0f;
            m.emissionWeight = 1.0f;
            readColorPlug(fnMat, "outColor", m.emissionColor[0], m.emissionColor[1], m.emissionColor[2]);
            m.flags |= 8u;
        } else if (mt == "aiStandardSurface" || mt == "standardSurface") {
            m.baseWeight = readFloatPlug(fnMat, "base", 1.0f);
            readColorPlug(fnMat, "baseColor", m.baseColor[0], m.baseColor[1], m.baseColor[2]);
            m.specWeight = readFloatPlug(fnMat, "specular", 1.0f);
            readColorPlug(fnMat, "specularColor", m.specColor[0], m.specColor[1], m.specColor[2]);
            m.specRoughness = std::max(0.02f, readFloatPlug(fnMat, "specularRoughness", 0.2f));
            m.specIOR = std::max(1.0f, readFloatPlug(fnMat, "specularIOR", 1.5f));
            m.metalness = std::clamp(readFloatPlug(fnMat, "metalness", 0.0f), 0.0f, 1.0f);
            m.coatWeight = readFloatPlug(fnMat, "coat", 0.0f);
            m.coatRoughness = std::max(0.01f, readFloatPlug(fnMat, "coatRoughness", 0.1f));
            m.coatIOR = std::max(1.0f, readFloatPlug(fnMat, "coatIOR", 1.5f));
            m.transmission = std::clamp(readFloatPlug(fnMat, "transmission", 0.0f), 0.0f, 1.0f);
            readColorPlug(fnMat, "transmissionColor", m.transColor[0], m.transColor[1], m.transColor[2]);
            m.transDepth = std::max(0.0f, readFloatPlug(fnMat, "transmissionDepth", 0.0f));
            readColorPlug(fnMat, "transmissionScatter", m.transScatter[0], m.transScatter[1], m.transScatter[2]);
            m.transScatterAniso = std::clamp(readFloatPlug(fnMat, "transmissionScatterAnisotropy", 0.0f), -0.95f, 0.95f);
            m.transExtraRough = std::clamp(readFloatPlug(fnMat, "transmissionExtraRoughness", 0.0f), 0.0f, 1.0f);
            m.transDispersion = std::max(0.0f, readFloatPlug(fnMat, "transmissionDispersion", 0.0f));
            m.thinFilmThickness = std::max(0.0f, readFloatPlug(fnMat, "thinFilmThickness", 0.0f));
            m.thinFilmIOR = std::max(1.0f, readFloatPlug(fnMat, "thinFilmIOR", 1.5f));
            m.sssWeight = std::clamp(readFloatPlug(fnMat, "subsurface", 0.0f), 0.0f, 1.0f);
            readColorPlug(fnMat, "subsurfaceColor", m.sssColor[0], m.sssColor[1], m.sssColor[2]);
            readColorPlug(fnMat, "subsurfaceRadius", m.sssRadius[0], m.sssRadius[1], m.sssRadius[2]);
            m.sssScale = std::max(0.0f, readFloatPlug(fnMat, "subsurfaceScale", 1.0f));
            m.sssAniso = std::clamp(readFloatPlug(fnMat, "subsurfaceAnisotropy", 0.0f), -0.95f, 0.95f);
            if (readBoolPlug(fnMat, "thinWalled", false)) m.flags |= 64u;
            m.emissionWeight = readFloatPlug(fnMat, "emission", 0.0f);
            readColorPlug(fnMat, "emissionColor", m.emissionColor[0], m.emissionColor[1], m.emissionColor[2]);
        } else {
            m.baseWeight = readFloatPlug(fnMat, "diffuse", 0.8f);
            readColorPlug(fnMat, "color", m.baseColor[0], m.baseColor[1], m.baseColor[2]);
        }
        int matIdx = static_cast<int>(upload.materials.size());
        upload.materials.push_back(m);
        proxyMayaOverrideMatCache[rec.overrideSgName] = matIdx;
        return matIdx;
    };

    // 5A. Standalone Proxies (aiStandIn / gpuCache / mayaUsdProxyShape)
    for (const auto& pn : gRtxActiveProxyNodes) {
        if (!pn.dagPath.isValid()) continue;
        bool v = false, pv = false, cs = false;
        readVisFlags(pn.dagPath, v, pv, cs);
        if (!v || (!pv && !cs)) continue;
        int32_t imIdx = ensureProxyAssetUploaded(pn.assetKey);
        if (imIdx < 0) continue;

        RtxLiveProxyBinding lp;
        lp.dagPath = pn.dagPath;
        lp.instMeshIdx = static_cast<uint32_t>(imIdx);
        lp.instanceMask = static_cast<uint8_t>((pv ? 0x01u : 0u) | (cs ? 0x02u : 0u) | 0x04u);
        lp.overrideMatIdx = resolveProxyOverrideMat(pn);
        gRtxLiveProxies.push_back(lp);
        ++visibleArnoldMeshes;
    }

    // 5B. MASH Instancers & Maya Particle Instancers (MFn::kInstancer)
    {
        std::unordered_map<std::string, int> instancerFallbackMatCache;
        std::unordered_map<unsigned long long, std::vector<RtxProtoSubInstance>> globalProtoCache;

        auto resolveMeshMatForPrototype = [&](const MDagPath& meshDp, int& outFullMat, const std::vector<MeshMaterialLookup::FaceRangeBucket>*& outPartial) {
            outFullMat = -1;
            outPartial = nullptr;
            unsigned long long mk = dagPathKey(meshDp);
            auto itA = gActiveMeshMap.find(mk);
            if (itA != gActiveMeshMap.end()) {
                outFullMat = itA->second.fullBucket;
                if (!itA->second.partialBuckets.empty()) outPartial = &itA->second.partialBuckets;
                // Ensure Arnold-owned flag so MASH prototype always renders in RTX
                if (outFullMat >= 0 && static_cast<size_t>(outFullMat) < upload.materials.size()) {
                    upload.materials[outFullMat].flags |= 2u;
                }
                if (outPartial) {
                    for (const auto& pb : *outPartial) {
                        if (pb.bucketIdx >= 0 && static_cast<size_t>(pb.bucketIdx) < upload.materials.size()) {
                            upload.materials[pb.bucketIdx].flags |= 2u;
                        }
                    }
                }
                return;
            }
            // Fallback: inspect Maya ShadingEngine (lambert/blinn/phong/standardSurface/surfaceShader)
            MStatus st;
            MFnMesh fnM(meshDp, &st);
            if (!st) return;
            MObjectArray shaders;
            MIntArray polyShaderIdx;
            const int nP = fnM.numPolygons(&st);
            if (!st || nP <= 0 || !getMeshConnectedShadersFast(meshDp, nP, shaders, polyShaderIdx, false) || shaders.length() == 0) return;
            MFnDependencyNode fnSg(shaders[0], &st);
            if (!st) return;
            std::string sgKey = fnSg.name().asChar();
            auto itB = bucketNameToMatIdx.find(sgKey);
            if (itB != bucketNameToMatIdx.end()) {
                outFullMat = itB->second;
                upload.materials[outFullMat].flags |= 2u;
                return;
            }
            auto itC = instancerFallbackMatCache.find(sgKey);
            if (itC != instancerFallbackMatCache.end()) {
                outFullMat = itC->second;
                return;
            }
            reatoon_rtx::RtxMaterial m = {};
            m.baseColor[0] = m.baseColor[1] = m.baseColor[2] = 0.65f;
            m.baseWeight = 0.85f;
            m.specColor[0] = m.specColor[1] = m.specColor[2] = 1.0f;
            m.specWeight = 0.35f;
            m.specRoughness = 0.35f;
            m.specIOR = 1.5f;
            m.opacity = 1.0f;
            m.baseTexIdx = m.pbrTexIdx = m.opacityTexIdx = m.normalTexIdx = m.emissionTexIdx = m.detailTexIdx = m.sssTexIdx = m.transTexIdx = m.coatTexIdx = m.transProjLayer = -1;
            m.flags = 2u; // always visible in RTX for MASH prototypes
            MPlug ssPlug = fnSg.findPlug("surfaceShader", true, &st);
            MPlugArray conns;
            if (st && ssPlug.connectedTo(conns, true, false) && conns.length() > 0) {
                MFnDependencyNode fnMat(conns[0].node(), &st);
                if (st) {
                    MString mt = fnMat.typeName();
                    if (mt == "surfaceShader") {
                        m.baseWeight = 0.0f;
                        m.emissionWeight = 1.0f;
                        readColorPlug(fnMat, "outColor", m.emissionColor[0], m.emissionColor[1], m.emissionColor[2]);
                        m.flags |= 8u;
                    } else if (mt == "standardSurface" || mt == "aiStandardSurface") {
                        m.baseWeight = readFloatPlug(fnMat, "base", 1.0f);
                        readColorPlug(fnMat, "baseColor", m.baseColor[0], m.baseColor[1], m.baseColor[2]);
                        m.specWeight = readFloatPlug(fnMat, "specular", 1.0f);
                        m.specRoughness = std::max(0.02f, readFloatPlug(fnMat, "specularRoughness", 0.2f));
                        m.metalness = std::clamp(readFloatPlug(fnMat, "metalness", 0.0f), 0.0f, 1.0f);
                        m.emissionWeight = readFloatPlug(fnMat, "emission", 0.0f);
                        readColorPlug(fnMat, "emissionColor", m.emissionColor[0], m.emissionColor[1], m.emissionColor[2]);
                    } else {
                        m.baseWeight = readFloatPlug(fnMat, "diffuse", 0.8f);
                        readColorPlug(fnMat, "color", m.baseColor[0], m.baseColor[1], m.baseColor[2]);
                        float tr = 0.0f, tg = 0.0f, tb = 0.0f;
                        readColorPlug(fnMat, "transparency", tr, tg, tb);
                        m.opacity = std::clamp(1.0f - (tr + tg + tb) / 3.0f, 0.0f, 1.0f);
                    }
                }
            }
            int matIdx = static_cast<int>(upload.materials.size());
            upload.materials.push_back(m);
            instancerFallbackMatCache[sgKey] = matIdx;
            outFullMat = matIdx;
        };

        MStatus ist;
        MItDag itInst(MItDag::kDepthFirst, MFn::kInstancer, &ist);
        for (; ist && !itInst.isDone(); itInst.next()) {
            MDagPath instDp;
            if (!itInst.getPath(instDp) || !instDp.isValid()) continue;
            bool v = false, pv = false, cs = false;
            readVisFlags(instDp, v, pv, cs);
            if (!v || (!pv && !cs)) continue;

            MFnInstancer fnInst(instDp, &ist);
            if (!ist) continue;
            MDagPathArray allPaths;
            MMatrixArray allMats;
            MIntArray startIdx, pathIdx;
            if (!fnInst.allInstances(allPaths, allMats, startIdx, pathIdx) || allMats.length() == 0 || allPaths.length() == 0) continue;

            RtxLiveInstancerBinding liveInst;
            liveInst.instancerPath = instDp;
            liveInst.instanceMask = static_cast<uint8_t>((pv ? 0x01u : 0u) | (cs ? 0x02u : 0u) | 0x04u);

            for (unsigned pi = 0; pi < allPaths.length(); ++pi) {
                MDagPath protoRoot = allPaths[pi];
                if (!protoRoot.isValid()) continue;
                unsigned long long pk = dagPathKey(protoRoot);
                auto itG = globalProtoCache.find(pk);
                if (itG != globalProtoCache.end()) {
                    liveInst.protoMap[pk] = itG->second;
                    continue;
                }

                std::vector<RtxProtoSubInstance> subs;
                reatoon_rtx::RtxInstanceMesh mergedMesh;
                MStatus pst;
                // MFnInstancer::allInstances() matrices map FROM prototype world space (pre-multiplied by protoWorld^-1)
                // TO particle world space (matching Maya VP2 & Arnold instancer instance_inherit_xform=1).
                // Keep merged BLAS vertices centered in protoRoot-local space for BVH precision, and restore protoRootMat in sub.relMat!
                MMatrix protoRootMat = protoRoot.inclusiveMatrix(&pst);
                if (!pst) protoRootMat.setToIdentity();
                MMatrix rootInv = protoRootMat.inverse();
                const bool protoRootHasXform = !protoRootMat.isEquivalent(MMatrix::identity, 1e-6);

                MItDag subIt;
                subIt.reset(protoRoot, MItDag::kDepthFirst, MFn::kInvalid);
                for (; !subIt.isDone(); subIt.next()) {
                    MDagPath cdp;
                    if (!subIt.getPath(cdp) || !cdp.isValid()) continue;
                    MFnDagNode fnC(cdp, &pst);
                    if (!pst || fnC.isIntermediateObject()) continue;

                    unsigned long long ck = dagPathKey(cdp);
                    auto itProxy = gRtxProxyNodeByDagKey.find(ck);
                    if (itProxy != gRtxProxyNodeByDagKey.end()) {
                        const auto& pRec = gRtxActiveProxyNodes[itProxy->second];
                        int32_t imIdx = ensureProxyAssetUploaded(pRec.assetKey);
                        if (imIdx >= 0) {
                            RtxProtoSubInstance sub;
                            sub.instMeshIdx = static_cast<uint32_t>(imIdx);
                            MMatrix cm = cdp.inclusiveMatrix(&pst);
                            if (pst && !cm.isEquivalent(MMatrix::identity, 1e-6)) {
                                sub.relMat = cm;
                                sub.hasRelMat = true;
                            }
                            sub.overrideMatIdx = resolveProxyOverrideMat(pRec);
                            subs.push_back(sub);
                        }
                        continue;
                    }

                    if (cdp.node().hasFn(MFn::kMesh)) {
                        int fMat = -1;
                        const std::vector<MeshMaterialLookup::FaceRangeBucket>* pB = nullptr;
                        resolveMeshMatForPrototype(cdp, fMat, pB);
                        if (fMat >= 0 || (pB && !pB->empty())) {
                            MMatrix relMat = cdp.inclusiveMatrix(&pst) * rootInv;
                            if (!pst) relMat.setToIdentity();
                            extractMeshToRtxGroup(cdp, fMat, pB, upload.materials, mergedMesh.geom, nullptr, &relMat);
                        }
                    }
                }

                if (!mergedMesh.geom.vertices.empty()) {
                    uint32_t meshIdx = static_cast<uint32_t>(upload.instanceMeshes.size());
                    upload.instanceMeshes.push_back(std::move(mergedMesh));
                    RtxProtoSubInstance sub;
                    sub.instMeshIdx = meshIdx;
                    sub.relMat = protoRootMat;
                    sub.hasRelMat = protoRootHasXform;
                    sub.overrideMatIdx = -1;
                    subs.push_back(sub);
                }

                globalProtoCache[pk] = subs;
                liveInst.protoMap[pk] = std::move(subs);
            }

            if (!liveInst.protoMap.empty()) {
                gRtxLiveInstancers.push_back(std::move(liveInst));
                ++visibleArnoldMeshes;
            }
        }
    }

    // 6. Arnold Mesh Light emissive TLAS surfaces (mask 0x05 when lightVisible=True, 0x04 for glossy/mirror reflections!)
    for (int mli = 0; mli < gPbrLightCount; ++mli) {
        const auto& sl = gPbrLights[mli];
        if (sl.type != 4 || !sl.meshLightMeshPath.isValid()) continue;
        reatoon_rtx::RtxMaterial mlMat = {};
        mlMat.opacity = 1.0f;
        mlMat.flags = 2u | 8u | 512u; // arnoldOwned | isUnlitEmission | isMeshLightSurface
        mlMat.baseTexIdx = mlMat.pbrTexIdx = mlMat.opacityTexIdx = mlMat.normalTexIdx = mlMat.emissionTexIdx = -1;
        mlMat.detailTexIdx = mlMat.sssTexIdx = mlMat.transTexIdx = mlMat.coatTexIdx = mlMat.transProjLayer = -1;
        mlMat.pad2 = static_cast<float>(mli);
        int32_t mlMatIdx = static_cast<int32_t>(upload.materials.size());
        upload.materials.push_back(mlMat);
        while (gRtxActiveToonData.size() < upload.materials.size()) {
            gRtxActiveToonData.push_back(reatoon_rtx::RtxToonData{});
        }
        reatoon_rtx::RtxInstanceMesh im;
        if (extractMeshToRtxGroup(sl.meshLightMeshPath, mlMatIdx, nullptr, upload.materials, im.geom, nullptr, &kIdentityMtx, 0u) &&
            (!im.geom.opaqueIndices.empty() || !im.geom.nonOpaqueIndices.empty())) {
            uint32_t imIdx = static_cast<uint32_t>(upload.instanceMeshes.size());
            upload.instanceMeshes.push_back(std::move(im));
            RtxLiveMeshLight lml;
            lml.meshPath = sl.meshLightMeshPath;
            lml.instMeshIdx = imIdx;
            lml.matIdx = mlMatIdx;
            lml.lightSlotIdx = mli;
            gRtxLiveMeshLights.push_back(std::move(lml));
            ++visibleArnoldMeshes;
        }
    }
    gRtxUploadedMeshLightSig = curMeshLightSig;

    uint64_t curInstHash = 0ull;
    bool unusedUnknownProto = false;
    collectLiveInstances(upload.instances, curInstHash, unusedUnknownProto);

    // Build contiguous CPU mirror of dynamic vertices matching RtxEngine's (dynGroupBoth, dynGroupShadowOnly, dynGroupPrimaryOnly) order
    uint32_t dynSlotOff[3] = {
        0u,
        static_cast<uint32_t>(upload.dynGroupBoth.vertices.size()),
        static_cast<uint32_t>(upload.dynGroupBoth.vertices.size() + upload.dynGroupShadowOnly.vertices.size())
    };
    gRtxDynVerts.reserve(upload.dynGroupBoth.vertices.size() + upload.dynGroupShadowOnly.vertices.size() + upload.dynGroupPrimaryOnly.vertices.size());
    gRtxDynVerts.insert(gRtxDynVerts.end(), upload.dynGroupBoth.vertices.begin(), upload.dynGroupBoth.vertices.end());
    gRtxDynVerts.insert(gRtxDynVerts.end(), upload.dynGroupShadowOnly.vertices.begin(), upload.dynGroupShadowOnly.vertices.end());
    gRtxDynVerts.insert(gRtxDynVerts.end(), upload.dynGroupPrimaryOnly.vertices.begin(), upload.dynGroupPrimaryOnly.vertices.end());
    for (auto& b : gRtxDynBindings) {
        b.globalDynVertOffset = dynSlotOff[std::min(b.groupSlot, 2u)] + b.localVertOffset;
    }

    // Compute exact global triMatBuf offset for every base static mesh (matches RtxEngine::uploadScene packing order!)
    {
        uint32_t slotBaseTri[3][2] = {};
        uint32_t curTri = 0u;
        slotBaseTri[0][0] = curTri; curTri += static_cast<uint32_t>(upload.groupBoth.opaqueTriMats.size());
        slotBaseTri[0][1] = curTri; curTri += static_cast<uint32_t>(upload.groupBoth.nonOpaqueTriMats.size());
        slotBaseTri[1][0] = curTri; curTri += static_cast<uint32_t>(upload.groupShadowOnly.opaqueTriMats.size());
        slotBaseTri[1][1] = curTri; curTri += static_cast<uint32_t>(upload.groupShadowOnly.nonOpaqueTriMats.size());
        slotBaseTri[2][0] = curTri; curTri += static_cast<uint32_t>(upload.groupPrimaryOnly.opaqueTriMats.size());
        slotBaseTri[2][1] = curTri; curTri += static_cast<uint32_t>(upload.groupPrimaryOnly.nonOpaqueTriMats.size());
        uint32_t slotBaseVert[3] = {
            0u,
            static_cast<uint32_t>(upload.groupBoth.vertices.size()),
            static_cast<uint32_t>(upload.groupBoth.vertices.size() + upload.groupShadowOnly.vertices.size())
        };
        for (auto& kv : gRtxBaseStaticMeshes) {
            auto& rec = kv.second;
            rec.globalFirstTri = slotBaseTri[std::min(rec.groupSlot, 2u)][rec.opaque ? 0 : 1] + rec.localTriStart;
            rec.globalVertStart = slotBaseVert[std::min(rec.groupSlot, 2u)] + rec.localVertStart;
        }
    }

    auto tExtract = std::chrono::steady_clock::now();
    const bool hasAnyRtxGeometry = (visibleArnoldMeshes > 0) ||
        !upload.groupBoth.vertices.empty() || !upload.groupShadowOnly.vertices.empty() || !upload.groupPrimaryOnly.vertices.empty() ||
        !upload.dynGroupBoth.vertices.empty() || !upload.dynGroupShadowOnly.vertices.empty() || !upload.dynGroupPrimaryOnly.vertices.empty() ||
        !upload.instances.empty();
    if (visibleArnoldMeshes == 0 && (gVolFogResolved.mode == 0u || !hasAnyRtxGeometry)) {
        // All Arnold meshes hidden by Display Layer / Isolate Select / Ctrl+H -> disable RTX cleanly for this view
        gRtxUploadedRev = gBucketRevision;
        gRtxUploadedGeomGen = gSceneGeomGeneration;
        gRtxUploadedVisHash = visHash;
        gRtxUploadedHasIso = hasIsoFilter;
        gRtxUploadedMatRev = gMaterialRevision;
        gRtxUploadedHasAnyMesh = false;
        gRtxHasBaseLayout = false;
    gArnoldOptsResolved = false;
    gArnoldOptsHandle = MObjectHandle();
        gRtxEngine.resetAccumulation();
        return false;
    }
    gRtxAsync.waitIdle();
    gRtxAsync.discardCompleted();
    gRtxGlValid = false;
    if (!gRtxActiveToonData.empty()) {
        gRtxEngine.uploadToonData(gRtxActiveToonData.data(), static_cast<uint32_t>(gRtxActiveToonData.size()));
    }
    if (!gRtxEngine.uploadScene(upload)) {
        gLastError = "RTX uploadScene failed: " + gRtxEngine.lastError();
        gRtxUploadedHasAnyMesh = false;
        gRtxHasBaseLayout = false;
        gRtxHasUploadFailure = true;
        gRtxFailedRev = gBucketRevision;
        gRtxFailedVisHash = visHash;
        gRtxFailedProxyRev = gRtxProxyRevision;
        gArnoldOptsResolved = false;
        gArnoldOptsHandle = MObjectHandle();
        return false;
    }
    gRtxHasUploadFailure = false;
    auto tUpload = std::chrono::steady_clock::now();
    auto ms = [](auto a, auto b) { return std::chrono::duration<double, std::milli>(b - a).count(); };
    size_t staticTris = (upload.groupBoth.opaqueTriMats.size() + upload.groupBoth.nonOpaqueTriMats.size() +
                         upload.groupShadowOnly.opaqueTriMats.size() + upload.groupShadowOnly.nonOpaqueTriMats.size() +
                         upload.groupPrimaryOnly.opaqueTriMats.size() + upload.groupPrimaryOnly.nonOpaqueTriMats.size());
    size_t dynTris = (upload.dynGroupBoth.opaqueTriMats.size() + upload.dynGroupBoth.nonOpaqueTriMats.size() +
                      upload.dynGroupShadowOnly.opaqueTriMats.size() + upload.dynGroupShadowOnly.nonOpaqueTriMats.size() +
                      upload.dynGroupPrimaryOnly.opaqueTriMats.size() + upload.dynGroupPrimaryOnly.nonOpaqueTriMats.size());
    std::ostringstream oss;
    oss << "init=" << static_cast<int>(ms(tStart, tInit))
        << "ms sky=" << static_cast<int>(ms(tInit, tSky))
        << "ms extract=" << static_cast<int>(ms(tSky, tExtract))
        << "ms gpuUpload+BVH=" << static_cast<int>(ms(tExtract, tUpload))
        << "ms staticTris=" << staticTris << " dynTris=" << dynTris
        << " dynMeshes=" << gRtxDynBindings.size()
        << " instMeshes=" << upload.instanceMeshes.size()
        << " instances=" << upload.instances.size()
        << " ml=" << gRtxLiveMeshLights.size()
        << " mlTris=" << gRtxMeshLightTris.size()
        << " tex=" << upload.textures.size();
    gRtxPerfLog = oss.str();
    gRtxUploadedRev = gBucketRevision;
    gRtxUploadedGeomGen = gSceneGeomGeneration;
    gRtxUploadedVisHash = visHash;
    gRtxUploadedHasIso = hasIsoFilter;
    gRtxUploadedProxyRev = gRtxProxyRevision;
    gRtxUploadedInstHash = curInstHash;
    gRtxUploadedMeshLightLiveSig = curMeshLightLiveSig;
    gRtxUploadedMatRev = gMaterialRevision;
    gRtxBaseNonToonCount = gHasNonToonObjects ? gNonToonObjects.length() : 0u;
    gRtxBaseNonToonHash = curNonToonHash;
    gRtxBaseProxyInstHash = curProxyInstHash;
    gRtxHasBaseLayout = true;
    refreshRtxBoundDynFlags();
    gRtxUploadedHasAnyMesh = true;
    gLastRtxSyncTime = curTimeNow;
    gLastRtxSyncFrame = gFrameCounter;
    gLastRtxSyncSelHash = curSelHash;
    gFrameProf.rtxSyncMs = ms(tStart, tUpload);
    return true;
}

class RtxCompositePass : public MUserRenderOperation {
public:
    RtxCompositePass() : MUserRenderOperation("ReaPencil_rtx_composite") {}
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }

    MStatus execute(const MDrawContext& context) override {
        if (!gRtxActiveThisFrame || !gRtxEngine.isAvailable()) return MS::kSuccess;
        unsigned int style = context.getDisplayStyle();
        bool isShaded = (style & (MFrameContext::kGouraudShaded | MFrameContext::kFlatShaded | MFrameContext::kTextured)) != 0;
        if (!isShaded) return MS::kSuccess;
        if (context.objectTypeExclusions() & MFrameContext::kExcludeMeshes) return MS::kSuccess;
        if (!ensureRtxGlPipeline()) return MS::kSuccess;

        int ox = 0, oy = 0, vw = 0, vh = 0;
        context.getViewportDimensions(ox, oy, vw, vh);
        if (vw <= 0 || vh <= 0) return MS::kSuccess;

        reatoon_rtx::RtxFrameParams fp = {};
        reatoon_rtx::RtxInteropFrame interopFrame = {};
        const uint16_t* rgba16f = nullptr;
        const float* depth32f = nullptr;
        uint32_t outColorW = 0, outColorH = 0, outDepthW = 0, outDepthH = 0;
        RtxAsyncCompleted asyncDone;
        RtxFgBurstFrame fgBurstCur;
        bool needUploadTex = false;
        bool usedZeroCopy = false;
        bool fgBurstHeldZeroCopy = false;
        GLuint zcColorTex = 0u, zcDepthTex = 0u, zcVolTex = 0u, zcDrawColorTex = 0u, zcSubFrameTex = 0u;
        GLuint zcWaitTexs[GlRtxInteropState::kMaxSyncTexs] = {};
        GLuint zcWaitNum = 0u;
        bool doReproject = false;
        bool effDlssAlpha = false;
        bool rtxOwnsAllShaded = gRtxHandlesAiToon || (!gHasNonToonObjects) || (!gRtxOnlyArnoldPrimary);
        bool presentingGenFrameNow = false;
        bool bakedBgThisDraw = false;
        bool isInteractive = (gRtxForceInteractionMode >= 0)
            ? (gRtxForceInteractionMode != 0)
            : (MGlobal::mayaState() == MGlobal::kInteractive);
        bool isPlaying = isPlaybackActive();
        bool inFastMotion = false;
        bool useHalfRes = false;

        auto tRtxRenderStart = std::chrono::steady_clock::now();
        bool fastFgSubFrame = false;
        if (gRtxFgPresentingSubFrame) {
            gRtxFgPresentingSubFrame = false;
            if (isPlaying && gRtxFgBurst.hasPending() &&
                gRtxFgBurst.displayW == static_cast<uint32_t>(vw) &&
                gRtxFgBurst.displayH == static_cast<uint32_t>(vh)) {
                fgBurstCur = std::move(gRtxFgBurst.frames[gRtxFgBurst.nextIndex++]);
                if (fgBurstCur.glTex != 0u && fgBurstCur.w > 0u && fgBurstCur.h > 0u) {
                    zcSubFrameTex = fgBurstCur.glTex;
                    outColorW = fgBurstCur.w;
                    outColorH = fgBurstCur.h;
                    needUploadTex = false;
                    doReproject = false;
                    presentingGenFrameNow = !fgBurstCur.isReal;
                    bakedBgThisDraw = gRtxFgBurst.bakedBgOnMiss;
                    effDlssAlpha = gRtxFgBurst.dlssActive;
                    rtxOwnsAllShaded = gRtxFgBurst.rtxOwnsAll;
                    fastFgSubFrame = true;
                } else if (!fgBurstCur.rgba16f.empty() && fgBurstCur.w > 0u && fgBurstCur.h > 0u) {
                    rgba16f = fgBurstCur.rgba16f.data();
                    outColorW = fgBurstCur.w;
                    outColorH = fgBurstCur.h;
                    needUploadTex = true;
                    doReproject = false;
                    presentingGenFrameNow = !fgBurstCur.isReal;
                    bakedBgThisDraw = gRtxFgBurst.bakedBgOnMiss;
                    effDlssAlpha = gRtxFgBurst.dlssActive;
                    rtxOwnsAllShaded = gRtxFgBurst.rtxOwnsAll;
                    fastFgSubFrame = true;
                }
            } else if (gRtxFgBurst.hasPending()) {
                gGlInterop.flushFgHoldSignal();
                gRtxFgBurst.clear();
            }
        }

        if (!fastFgSubFrame) {
            MStatus st;
            MMatrix viewProj = context.getMatrix(MFrameContext::kViewProjMtx, &st);
            if (!st) return MS::kSuccess;
            MMatrix invViewProj = viewProj.inverse();
            MStatus stView, stProj;
            MMatrix viewMtx = context.getMatrix(MFrameContext::kViewMtx, &stView);
            MMatrix projMtx = context.getMatrix(MFrameContext::kProjectionMtx, &stProj);

            for (int r = 0; r < 4; ++r) {
                for (int c = 0; c < 4; ++c) {
                    fp.viewProj[r * 4 + c] = static_cast<float>(viewProj(r, c));
                    fp.invViewProj[r * 4 + c] = static_cast<float>(invViewProj(r, c));
                    fp.skyInvRot[r * 4 + c] = static_cast<float>(gSkyInvRot(r, c));
                }
            }
            if (stView && stProj) {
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
            fp.camPos[0] = gMainEyeVector[0];
            fp.camPos[1] = gMainEyeVector[1];
            fp.camPos[2] = gMainEyeVector[2];
            if (gRtxCamBasisValid) {
                std::memcpy(fp.camRight, gRtxCamRight, sizeof(fp.camRight));
                std::memcpy(fp.camUp, gRtxCamUp, sizeof(fp.camUp));
                std::memcpy(fp.camFwd, gRtxCamFwd, sizeof(fp.camFwd));
                fp.camNear = gRtxCamNear;
                fp.camFar = gRtxCamFar;
                fp.camFovY = gRtxCamFovY;
                fp.camIsOrtho = gRtxCamIsOrtho;
            }
            if (gUseRaytracedDofThisFrame && gFrameDof.enabled && !gRtxCamIsOrtho) {
                fp.dofFocusDist = gFrameDof.focusDist;
                fp.dofApertureRadius = gFrameDof.apertureRadius;
                fp.dofBlades = gFrameDof.blades;
                fp.dofRotationRad = gFrameDof.rotationRad;
                fp.dofCurvature = gFrameDof.curvature;
                fp.dofAspectRatio = gFrameDof.aspectRatio;
            } else {
                fp.dofApertureRadius = 0.0f;
            }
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
            // Read Arnold's exact GI_diffuse_depth, GI_specular_depth, GI_transmission_depth & GI_volume_depth (cached MObjectHandle!)
            uint32_t arnDiffDepth = 1u, arnSpecDepth = 1u, arnTransDepth = 8u, arnVolDepth = 0u;
            {
                if (!gArnoldOptsResolved || !gArnoldOptsHandle.isValid()) {
                    gArnoldOptsHandle = MObjectHandle();
                    MSelectionList arnOptSel;
                    MObject arnOptObj;
                    if (arnOptSel.add("defaultArnoldRenderOptions") && arnOptSel.getDependNode(0, arnOptObj)) {
                        gArnoldOptsHandle = MObjectHandle(arnOptObj);
                    }
                    gArnoldOptsResolved = true;
                }
                if (gArnoldOptsHandle.isValid()) {
                    MFnDependencyNode fnArn(gArnoldOptsHandle.object());
                    MStatus s1, s2, s3, s4;
                    MPlug p1 = fnArn.findPlug("GIDiffuseDepth", true, &s1);
                    MPlug p2 = fnArn.findPlug("GISpecularDepth", true, &s2);
                    MPlug p3 = fnArn.findPlug("GITransmissionDepth", true, &s3);
                    MPlug p4 = fnArn.findPlug("GIVolumeDepth", true, &s4);
                    if (s1) arnDiffDepth = static_cast<uint32_t>(std::clamp(p1.asInt(), 0, 8));
                    if (s2) arnSpecDepth = static_cast<uint32_t>(std::clamp(p2.asInt(), 0, 8));
                    if (s3) arnTransDepth = static_cast<uint32_t>(std::clamp(p3.asInt(), 0, 12));
                    if (s4) arnVolDepth = static_cast<uint32_t>(std::clamp(p4.asInt(), 0, 8));
                }
            }
            fp.maxDiffDepth = arnDiffDepth;
            fp.maxSpecDepth = arnSpecDepth;
            fp.maxTransDepth = arnTransDepth;
            fp.maxVolumeDepth = arnVolDepth;
            fp.maxBounces = std::max(std::max(gRtxMaxBounces, arnDiffDepth + arnSpecDepth + 1u), arnTransDepth + 2u);
            fp.enableDenoise = gRtxDenoise && (gRtxDenoiseMode != 0u);
            fp.denoiseMode = gRtxDenoise ? gRtxDenoiseMode : 0u;
            fp.upscaler = gRtxUpscaler;
            fp.cameraViewId = gCameraViewId;
            fp.dlssMode = gRtxDlssMode;
            fp.orbitBoostMode = gRtxOrbitBoostMode;

            // Track Maya timeline playback cadence & discontinuities for DLSS Frame Generation
            // (Skip when FullViewportFgPass owns FG on this frame so playback cadence is never double-counted!)
            const bool enteredPlayback = isPlaying && !gRtxPrevFramePlaying;
            const bool exitedPlayback = !isPlaying && gRtxPrevFramePlaying;
            const double curTimelineVal = MAnimControl::currentTime().value();
            bool fgDiscontinuity = enteredPlayback;
            auto tNowCam = std::chrono::steady_clock::now();
            if (!gUseFullViewportFgThisFrame) {
                if (isPlaying) {
                    fgDiscontinuity = computePlaybackFgDiscontinuity(curTimelineVal, enteredPlayback, tNowCam);
                } else {
                    if (exitedPlayback) {
                        gGlInterop.flushFgHoldSignal();
                        gRtxFgBurst.clear();
                        gRtxEngine.resetFrameGen();
                    }
                    gRtxHasPrevPlaybackTime = false;
                    gRtxPrevPlaybackDir = 0;
                    gRtxPlaybackRealRenderMs = 0.0;
                    gRtxCurrentFrameIsRealPlayback = false;
                    gRtxPlaybackRealFrames = 0u;
                    gRtxFgAutoCandidateFrames = 0u;
                    gRtxPrevFramePlaying = false;
                }
            }

            // Track actual camera movement so Hybrid / Fast Orbit NEVER stays stuck in fastMotion
            // when the camera is stationary (even if Maya's inUserInteraction lingers)!
            bool camMovedNow = false;
            if (gRtxPrevCamVpValid) {
                for (int mi = 0; mi < 16; ++mi) {
                    if (std::fabs(fp.viewProj[mi] - gRtxPrevCamVp[mi]) > 1e-5f) {
                        camMovedNow = true;
                        break;
                    }
                }
            }
            std::memcpy(gRtxPrevCamVp, fp.viewProj, sizeof(gRtxPrevCamVp));
            gRtxPrevCamVpValid = true;
            if (camMovedNow) {
                gRtxLastCamMoveTime = tNowCam;
            }
            double msSinceCamMove = (gRtxLastCamMoveTime.time_since_epoch().count() > 0)
                ? std::chrono::duration<double, std::milli>(tNowCam - gRtxLastCamMoveTime).count()
                : 1e9;
            bool camActivelyMoving = camMovedNow || (msSinceCamMove < 120.0);
            inFastMotion = (gRtxForceInteractionMode >= 0)
                ? (gRtxForceInteractionMode != 0)
                : ((isInteractive || gRtxBatchSpp <= 1u) && (isPlaying || (gInInteractionThisFrame && camActivelyMoving) || gRtxDeformedThisFrame || gSetupTimeChangedThisFrame));
            gRtxPrevFrameFastMotion = inFastMotion;
            fp.inInteraction = inFastMotion;
            fp.inPlayback = isPlaying;
            fp.targetSamples = gRtxTargetSamples;
            fp.indirectClamp = 30.0f;

            // Resolve active DLSS Frame Generation multiplier (playback-only!)
            // When FullViewportFgPass handles FG post-composite (aiToon/hybrid), keep internal RTX FG disabled (1x)
            // so DLSS-G runs ONCE on the full unified viewport image (RTX + aiToon + non-toon + fog)!
            const int fgMaxMult = (gRtxUpscaler == 0u && gRtxEngine.isDlssFgAvailable()) ? gRtxEngine.dlssFgMaxMultiplier() : 1;
            const uint32_t fgMult = (!gUseFullViewportFgThisFrame && isPlaying && isInteractive && gRtxDlssFgMode != 0u && fgMaxMult >= 2 && vw >= 64 && vh >= 64)
                ? resolveDlssFgMultiplier(gRtxDlssFgMode, fgMaxMult, gRtxPlaybackEmaIntervalMs, getPrimaryDisplayHz(), gRtxPlaybackRealRenderMs)
                : 1u;
            if (!gUseFullViewportFgThisFrame) {
                gRtxDlssFgActiveMult = fgMult;
            }
            const bool dlssFgActive = (fgMult >= 2u);
            fp.dlssFgMultiplier = fgMult;
            fp.fgUseSceneMotion = gRtxUpscaler == 1u && gUseFullViewportFgThisFrame;
            fp.dlssFgReset = fgDiscontinuity;
            fp.fgFillBgOnMiss = dlssFgActive && rtxOwnsAllShaded && (gRtxHandlesAiToon || !gHasAiToonBuckets);
            fp.fgBgGradient = gRtxBgGradient;
            fp.fgBgTop[0] = gRtxBgC1[0]; fp.fgBgTop[1] = gRtxBgC1[1]; fp.fgBgTop[2] = gRtxBgC1[2];
            fp.fgBgBot[0] = gRtxBgC2[0]; fp.fgBgBot[1] = gRtxBgC2[1]; fp.fgBgBot[2] = gRtxBgC2[2];

            if (inFastMotion) {
                fp.sppThisFrame = gRtxSppInteractive;
            } else if (!isInteractive) {
                fp.sppThisFrame = gRtxBatchSpp;
            } else {
                fp.sppThisFrame = gRtxSppIdle;
            }

            // Dynamic Resolution (50% during drag when DLSS & DLSS-FG are off; 40% when Orbit Boost is active & DLSS is off)
            bool dlssActive = (!gUseRaytracedDofThisFrame) &&
                              (((gRtxDlssMode >= 1u && gRtxDlssMode <= 5u &&
                                 (gRtxUpscaler ? ((gRtxUpscaler != 1u || !gRtxCamIsOrtho) && gRtxEngine.upscalerStatus(gRtxUpscaler) >= 0)
                                               : gRtxEngine.isDlssAvailable())) ||
                                (gRtxUpscaler == 0u && gRtxDenoise && gRtxDenoiseMode == 3u && gRtxEngine.isDlssRrAvailable())) &&
                               vw >= 64 && vh >= 64);
            useHalfRes = (!dlssActive) && (!dlssFgActive) && isInteractive && (gRtxDynamicResEnabled || gRtxOrbitBoostMode >= 1u) && inFastMotion && vw >= 256 && vh >= 256;
            float dynScale = (gRtxOrbitBoostMode >= 1u) ? 0.40f : 0.50f;
            uint32_t rw = useHalfRes ? static_cast<uint32_t>(std::max(static_cast<int>(vw * dynScale), 64)) : static_cast<uint32_t>(vw);
            uint32_t rh = useHalfRes ? static_cast<uint32_t>(std::max(static_cast<int>(vh * dynScale), 64)) : static_cast<uint32_t>(vh);
            gRtxLastFrameHalfRes = useHalfRes;
            effDlssAlpha = dlssActive;

            // Convert active PBR lights -> RtxLight
            std::vector<reatoon_rtx::RtxLight> rtxLights;
            rtxLights.reserve(static_cast<size_t>(gPbrLightCount));
            for (int i = 0; i < gPbrLightCount; ++i) {
                const auto& sl = gPbrLights[i];
                reatoon_rtx::RtxLight rl = {};
                rl.pos[0] = sl.posType[0]; rl.pos[1] = sl.posType[1]; rl.pos[2] = sl.posType[2];
                rl.type = static_cast<uint32_t>(sl.type);
                rl.dir[0] = sl.dirFlags[0]; rl.dir[1] = sl.dirFlags[1]; rl.dir[2] = sl.dirFlags[2];
                uint32_t baseFlags = static_cast<uint32_t>(static_cast<int>(sl.dirFlags[3] + 0.5f)) & 7u;
                rl.flags = baseFlags | (sl.castShadows ? 8u : 0u) | (sl.castVolShadows ? 16u : 0u)
                         | (sl.meshLightVisible ? 32u : 0u) | (sl.meshLightHasTlasSurface ? 64u : 0u);
                rl.colorInt[0] = sl.colorInt[0]; rl.colorInt[1] = sl.colorInt[1]; rl.colorInt[2] = sl.colorInt[2];
                rl.radius = (sl.type == 4) ? sl.meshLightRadius : sl.extra[3];
                rl.extra[0] = sl.extra[0]; rl.extra[1] = sl.extra[1]; rl.extra[2] = sl.extra[2]; rl.extra[3] = sl.extra[3];
                rl.axisU[0] = sl.axisU[0]; rl.axisU[1] = sl.axisU[1]; rl.axisU[2] = sl.axisU[2];
                rl.diffScale = sl.axisU[3];
                rl.axisV[0] = sl.axisV[0]; rl.axisV[1] = sl.axisV[1]; rl.axisV[2] = sl.axisV[2];
                rl.specScale = sl.axisV[3];
                rl.decay[0] = sl.decay[0]; rl.decay[1] = sl.decay[1]; rl.decay[2] = sl.decay[2]; rl.decay[3] = sl.decay[3];
                rl.volumeScale = sl.volumeScale;
                rl.indirectScale = sl.indirectScale;
                rl.goboTexIdx = sl.goboTexId;
                rl.goboDensity = sl.goboDensity;
                rl.blockerMaskLo = sl.blockerMaskLo;
                rl.blockerMaskHi = sl.blockerMaskHi;
                rl.shadowDensity = std::clamp(sl.shadowDensity, 0.0f, 1.0f);
                uint32_t qRnd = static_cast<uint32_t>(std::clamp(sl.quadRoundness, 0.0f, 1.0f) * 65535.0f + 0.5f);
                uint32_t qSft = static_cast<uint32_t>(std::clamp(sl.quadSoftEdge, 0.0f, 1.0f) * 65535.0f + 0.5f);
                rl.quadShapePacked = (qRnd & 0xFFFFu) | ((qSft & 0xFFFFu) << 16u);
                rtxLights.push_back(rl);
            }

            // Populate resolved atmospheric volumetric fog parameters (0=Off -> zero GPU overhead!)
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

            const uint64_t curSceneGen = (static_cast<uint64_t>(gBucketRevision) << 32)
                                       ^ (static_cast<uint64_t>(gSceneGeomGeneration) << 16)
                                       ^ static_cast<uint64_t>(gMaterialRevision);

            // Tier-2 Hybrid 120fps Async 3D Depth Reprojection:
            // Activates ONLY during active camera orbit on heavy scenes (>22ms RTX) when mode == 2 (never during playback!).
            const bool wantHybridAsync = (gRtxOrbitBoostMode == 2u)
                                      && isInteractive
                                      && inFastMotion
                                      && !isPlaying
                                      && !gRtxDeformedThisFrame
                                      && gRtxGlValid
                                      && (gRtxGlSceneGen == curSceneGen)
                                      && (gRtxGlDisplayW == static_cast<uint32_t>(vw))
                                      && (gRtxGlDisplayH == static_cast<uint32_t>(vh))
                                      && (gRtxAsync.isBusy() || gRtxLastSyncRenderMs > 22.0);

            if (wantHybridAsync) {
                if (gRtxAsync.tryConsumeCompleted(asyncDone) &&
                    asyncDone.sceneGen == curSceneGen &&
                    asyncDone.displayW == static_cast<uint32_t>(vw) &&
                    asyncDone.displayH == static_cast<uint32_t>(vh) &&
                    asyncDone.colorW > 0u && asyncDone.colorH > 0u &&
                    asyncDone.depthW > 0u && asyncDone.depthH > 0u &&
                    asyncDone.colorRgba16f.size() >= static_cast<size_t>(asyncDone.colorW) * asyncDone.colorH * 4u &&
                    asyncDone.depth32f.size() >= static_cast<size_t>(asyncDone.depthW) * asyncDone.depthH) {
                    rgba16f = asyncDone.colorRgba16f.data();
                    outColorW = asyncDone.colorW;
                    outColorH = asyncDone.colorH;
                    depth32f = asyncDone.depth32f.data();
                    outDepthW = asyncDone.depthW;
                    outDepthH = asyncDone.depthH;
                    gRtxGlDepthJitter[0] = asyncDone.depthJitterX;
                    gRtxGlDepthJitter[1] = asyncDone.depthJitterY;
                    std::memcpy(gRtxGlViewProj, asyncDone.viewProj, sizeof(gRtxGlViewProj));
                    std::memcpy(gRtxGlInvViewProj, asyncDone.invViewProj, sizeof(gRtxGlInvViewProj));
                    gRtxGlDlssActive = asyncDone.dlssActive;
                    gRtxLastSyncRenderMs = asyncDone.renderMs;
                    if (asyncDone.volW > 0 && asyncDone.volH > 0 &&
                        asyncDone.volFogRgba16f.size() >= static_cast<size_t>(asyncDone.volW) * asyncDone.volH * 4u) {
                        gRtxAsyncVolFogHold = std::move(asyncDone.volFogRgba16f);
                        gRtxVolFogPtr = gRtxAsyncVolFogHold.data();
                        gRtxVolFogW = asyncDone.volW;
                        gRtxVolFogH = asyncDone.volH;
                    } else {
                        gRtxVolFogPtr = nullptr;
                        gRtxVolFogW = gRtxVolFogH = 0;
                    }
                    needUploadTex = true;
                }
                bool camMoved = false;
                for (int mi = 0; mi < 16; ++mi) {
                    if (std::fabs(fp.viewProj[mi] - gRtxGlViewProj[mi]) > 1e-5f) {
                        camMoved = true;
                        break;
                    }
                }
                if (camMoved || !gRtxAsync.isBusy()) {
                    RtxAsyncJob job;
                    job.fp = fp;
                    job.lights = std::move(rtxLights);
                    if (fp.lightBlockerCount > 0u) {
                        job.blockers.assign(gRtxLightBlockers.begin(), gRtxLightBlockers.begin() + fp.lightBlockerCount);
                    }
                    job.meshLightTris = gRtxMeshLightTris;
                    job.vw = static_cast<uint32_t>(vw);
                    job.vh = static_cast<uint32_t>(vh);
                    job.rw = rw;
                    job.rh = rh;
                    job.dlssActive = dlssActive;
                    job.sceneGen = curSceneGen;
                    gRtxAsync.submitLatest(std::move(job));
                }

                doReproject = camMoved;
                effDlssAlpha = gRtxGlDlssActive;
                gRtxLastFrameReprojected = doReproject;
            } else {
                gGlInterop.flushPendingSignal();
                gGlInterop.flushFgHoldSignal();
                gRtxAsync.waitIdle();
                gRtxAsync.discardCompleted();
                gRtxLastFrameReprojected = false;

                if (fp.lightBlockerCount > 0u) {
                    gRtxEngine.uploadLightBlockers(gRtxLightBlockers.data(), fp.lightBlockerCount);
                }
                gRtxEngine.uploadMeshLightTris(gRtxMeshLightTris.data(), static_cast<uint32_t>(gRtxMeshLightTris.size()));
                gRtxVolFogPtr = nullptr;
                gRtxVolFogW = 0;
                gRtxVolFogH = 0;

                const bool tryZeroCopy = gGlInterop.isAvailable();
                if (!gRtxEngine.renderFrame(
                        fp, rtxLights,
                        static_cast<uint32_t>(vw), static_cast<uint32_t>(vh),
                        rw, rh,
                        rgba16f, outColorW, outColorH,
                        depth32f, outDepthW, outDepthH,
                        &gRtxVolFogPtr, &gRtxVolFogW, &gRtxVolFogH,
                        tryZeroCopy ? &interopFrame : nullptr)) {
                    return MS::kSuccess;
                }

                GLuint zcFgGenTexs[reatoon_rtx::kRtxFgMaxGenFrames] = {};
                uint32_t zcFgGenReady = 0u;
                if (interopFrame.valid) {
                    zcColorTex = gGlInterop.importOrGetTex(gGlInterop.colorSlots, gGlInterop.colorNext, interopFrame.color, GL_RGBA16F);
                    zcDepthTex = gGlInterop.importOrGetTex(gGlInterop.depthSlots, gGlInterop.depthNext, interopFrame.depth, GL_R32F);
                    zcVolTex = interopFrame.hasVolFog
                        ? gGlInterop.importOrGetTex(gGlInterop.volSlots, gGlInterop.volNext, interopFrame.volFog, GL_RGBA16F)
                        : 0u;
                    GLuint zcSem = gGlInterop.importOrGetSem(interopFrame.fenceNtHandle, interopFrame.fenceGen);
                    if (zcColorTex != 0u && zcDepthTex != 0u && zcSem != 0u && (!interopFrame.hasVolFog || zcVolTex != 0u)) {
                        usedZeroCopy = true;
                        needUploadTex = false;
                        zcDrawColorTex = zcColorTex;
                        zcWaitNum = 0u;
                        zcWaitTexs[zcWaitNum++] = zcColorTex;
                        zcWaitTexs[zcWaitNum++] = zcDepthTex;
                        if (interopFrame.hasVolFog && zcVolTex != 0u) {
                            zcWaitTexs[zcWaitNum++] = zcVolTex;
                        }
                        if (dlssFgActive && interopFrame.fgGenCount > 0u) {
                            bool fgImpFail = false;
                            const uint32_t nGen = std::min(interopFrame.fgGenCount, reatoon_rtx::kRtxFgMaxGenFrames);
                            bool allGenOk = true;
                            for (uint32_t gi = 0u; gi < nGen; ++gi) {
                                zcFgGenTexs[gi] = gGlInterop.importSlotInternal(
                                    gGlInterop.fgGenSlots[gi], interopFrame.fgGen[gi], GL_RGBA16F, fgImpFail);
                                if (zcFgGenTexs[gi] == 0u) {
                                    allGenOk = false;
                                    break;
                                }
                            }
                            if (allGenOk) {
                                zcFgGenReady = nGen;
                                for (uint32_t gi = 0u; gi < nGen && zcWaitNum < GlRtxInteropState::kMaxSyncTexs; ++gi) {
                                    zcWaitTexs[zcWaitNum++] = zcFgGenTexs[gi];
                                }
                            }
                        }
                    } else {
                        // First-import GL failure: seamlessly fall back to CPU readback on this frame
                        gGlInterop.disabled = true;
                        gRtxEngine.waitInteropDx12Done();
                        interopFrame = reatoon_rtx::RtxInteropFrame{};
                        gRtxVolFogPtr = nullptr;
                        gRtxVolFogW = 0;
                        gRtxVolFogH = 0;
                        if (!gRtxEngine.renderFrame(
                                fp, rtxLights,
                                static_cast<uint32_t>(vw), static_cast<uint32_t>(vh),
                                rw, rh,
                                rgba16f, outColorW, outColorH,
                                depth32f, outDepthW, outDepthH,
                                &gRtxVolFogPtr, &gRtxVolFogW, &gRtxVolFogH,
                                nullptr)) {
                            return MS::kSuccess;
                        }
                        needUploadTex = true;
                        gRtxEngine.getCompDepthJitter(gRtxGlDepthJitter[0], gRtxGlDepthJitter[1]);
                    }
                } else {
                    needUploadTex = true;
                    gRtxEngine.getCompDepthJitter(gRtxGlDepthJitter[0], gRtxGlDepthJitter[1]);
                }
                std::memcpy(gRtxGlViewProj, fp.viewProj, sizeof(gRtxGlViewProj));
                std::memcpy(gRtxGlInvViewProj, fp.invViewProj, sizeof(gRtxGlInvViewProj));
                gRtxGlSceneGen = curSceneGen;
                gRtxGlDisplayW = static_cast<uint32_t>(vw);
                gRtxGlDisplayH = static_cast<uint32_t>(vh);
                gRtxGlDlssActive = dlssActive;
                gRtxGlValid = true;

                // Queue DLSS-G intermediate frames [G1..GK, Real]: display G1 immediately, pace G2..GK + Real via PreciseTimer
                if (usedZeroCopy && dlssFgActive && zcFgGenReady > 0u) {
                    gRtxFgBurst.clear();
                    gRtxFgBurst.frames.reserve(zcFgGenReady);
                    for (uint32_t gi = 1u; gi < zcFgGenReady; ++gi) {
                        RtxFgBurstFrame bf;
                        bf.glTex = zcFgGenTexs[gi];
                        bf.w = interopFrame.fgGen[gi].width;
                        bf.h = interopFrame.fgGen[gi].height;
                        bf.isReal = false;
                        gRtxFgBurst.frames.push_back(std::move(bf));
                    }
                    {
                        RtxFgBurstFrame realF;
                        realF.glTex = zcColorTex;
                        realF.w = interopFrame.color.width;
                        realF.h = interopFrame.color.height;
                        realF.isReal = true;
                        gRtxFgBurst.frames.push_back(std::move(realF));
                    }
                    gRtxFgBurst.nextIndex = 0;
                    gRtxFgBurst.timelineTime = curTimelineVal;
                    if (gRtxSetupCamWorldValid) {
                        std::memcpy(gRtxFgBurst.camWorld, gRtxSetupCamWorld, sizeof(gRtxFgBurst.camWorld));
                        gRtxFgBurst.camWorldValid = true;
                    } else {
                        gRtxFgBurst.camWorldValid = false;
                    }
                    gRtxFgBurst.displayW = static_cast<uint32_t>(vw);
                    gRtxFgBurst.displayH = static_cast<uint32_t>(vh);
                    gRtxFgBurst.sceneGen = gSetupSceneGenThisFrame;
                    gRtxFgBurst.bakedBgOnMiss = fp.fgFillBgOnMiss;
                    gRtxFgBurst.rtxOwnsAll = rtxOwnsAllShaded;
                    gRtxFgBurst.dlssActive = dlssActive;
                    gRtxFgBurst.zeroCopy = true;
                    gRtxFgBurst.zcDepthTex = zcDepthTex;
                    gRtxFgBurst.panelName = gSetupPanelNameThisFrame;
                    gRtxFgBurst.hasNextPresentTime = false;
                    gRtxFgGeneratedTotal += zcFgGenReady;
                    computeFgBurstPacing(zcFgGenReady, gRtxFgBurst.frames.size(), gFrameProf.frameStart);

                    zcDrawColorTex = zcFgGenTexs[0];
                    presentingGenFrameNow = true;
                    bakedBgThisDraw = fp.fgFillBgOnMiss;
                    fgBurstHeldZeroCopy = true;
                } else {
                    const uint32_t genCount = (!usedZeroCopy && dlssFgActive) ? gRtxEngine.generatedFrameCount() : 0u;
                    if (genCount > 0u && rgba16f && outColorW > 0u && outColorH > 0u) {
                        uint32_t g0W = 0u, g0H = 0u;
                        const uint16_t* g0Ptr = gRtxEngine.getGeneratedFrame(0u, g0W, g0H);
                        if (g0Ptr && g0W == static_cast<uint32_t>(vw) && g0H == static_cast<uint32_t>(vh)) {
                            gRtxFgBurst.clear();
                            gRtxFgBurst.frames.reserve(genCount);
                            for (uint32_t gi = 1u; gi < genCount; ++gi) {
                                uint32_t gw = 0u, gh = 0u;
                                const uint16_t* gp = gRtxEngine.getGeneratedFrame(gi, gw, gh);
                                if (gp && gw > 0u && gh > 0u) {
                                    RtxFgBurstFrame bf;
                                    bf.w = gw;
                                    bf.h = gh;
                                    bf.isReal = false;
                                    bf.rgba16f.assign(gp, gp + static_cast<size_t>(gw) * gh * 4u);
                                    gRtxFgBurst.frames.push_back(std::move(bf));
                                }
                            }
                            {
                                RtxFgBurstFrame realF;
                                realF.w = outColorW;
                                realF.h = outColorH;
                                realF.isReal = true;
                                realF.rgba16f.assign(rgba16f, rgba16f + static_cast<size_t>(outColorW) * outColorH * 4u);
                                gRtxFgBurst.frames.push_back(std::move(realF));
                            }
                            gRtxFgBurst.nextIndex = 0;
                            gRtxFgBurst.timelineTime = curTimelineVal;
                            if (gRtxSetupCamWorldValid) {
                                std::memcpy(gRtxFgBurst.camWorld, gRtxSetupCamWorld, sizeof(gRtxFgBurst.camWorld));
                                gRtxFgBurst.camWorldValid = true;
                            } else {
                                gRtxFgBurst.camWorldValid = false;
                            }
                            gRtxFgBurst.displayW = static_cast<uint32_t>(vw);
                            gRtxFgBurst.displayH = static_cast<uint32_t>(vh);
                            gRtxFgBurst.sceneGen = gSetupSceneGenThisFrame;
                            gRtxFgBurst.bakedBgOnMiss = fp.fgFillBgOnMiss;
                            gRtxFgBurst.rtxOwnsAll = rtxOwnsAllShaded;
                            gRtxFgBurst.dlssActive = dlssActive;
                            gRtxFgBurst.panelName = gSetupPanelNameThisFrame;
                            gRtxFgBurst.hasNextPresentTime = false;
                            gRtxFgGeneratedTotal += genCount;
                            computeFgBurstPacing(genCount, gRtxFgBurst.frames.size(), gFrameProf.frameStart);

                            // Present G1 right now on this execute() call
                            rgba16f = g0Ptr;
                            outColorW = g0W;
                            outColorH = g0H;
                            presentingGenFrameNow = true;
                            bakedBgThisDraw = fp.fgFillBgOnMiss;
                        }
                    }
                }
            }
            auto tRtxRenderEndTmp = std::chrono::steady_clock::now();
            double elapsedRtxMs = std::chrono::duration<double, std::milli>(tRtxRenderEndTmp - tRtxRenderStart).count();
            gFrameProf.rtxRenderMs = elapsedRtxMs;
            if (!wantHybridAsync && inFastMotion && !isPlaying) {
                gRtxLastSyncRenderMs = elapsedRtxMs;
            }
        } else {
            gFrameProf.rtxRenderMs = 0.0;
        }
        auto tRtxRenderEnd = std::chrono::steady_clock::now();

        // Save OpenGL state
        GLint prevProg = 0, prevVao = 0, prevActiveTex = 0, prevTex0 = 0, prevTex1 = 0, prevTex2 = 0;
        GLint prevViewport[4] = { ox, oy, vw, vh };
        GLboolean prevBlend = glIsEnabled(GL_BLEND);
        GLboolean prevDepth = glIsEnabled(GL_DEPTH_TEST);
        GLboolean prevCull = glIsEnabled(GL_CULL_FACE);
        GLboolean prevScissor = glIsEnabled(GL_SCISSOR_TEST);
        GLboolean prevDepthMask = GL_TRUE;
        GLint prevDepthFunc = GL_LESS;
        glGetIntegerv(GL_CURRENT_PROGRAM, &prevProg);
        glGetIntegerv(GL_VERTEX_ARRAY_BINDING, &prevVao);
        glGetIntegerv(GL_ACTIVE_TEXTURE, &prevActiveTex);
        glGetIntegerv(GL_VIEWPORT, prevViewport);
        glGetBooleanv(GL_DEPTH_WRITEMASK, &prevDepthMask);
        glGetIntegerv(GL_DEPTH_FUNC, &prevDepthFunc);

        if (usedZeroCopy) {
            gGlInterop.waitDx12(interopFrame.dx12DoneFenceVal, zcWaitTexs, zcWaitNum);
            gRtxActiveColorTex = zcColorTex;
            gRtxActiveDepthTex = zcDepthTex;
            gRtxGlColorW = interopFrame.color.width;
            gRtxGlColorH = interopFrame.color.height;
            gRtxGlDepthW = interopFrame.depth.width;
            gRtxGlDepthH = interopFrame.depth.height;
            gRtxGlDepthJitter[0] = interopFrame.depthJitterX;
            gRtxGlDepthJitter[1] = interopFrame.depthJitterY;
            if (interopFrame.hasVolFog && zcVolTex != 0u) {
                gRtxActiveVolTex = zcVolTex;
                gRtxActiveVolIsInterop = true;
                gRtxVolFogPtr = nullptr;
                gRtxVolFogW = interopFrame.volFog.width;
                gRtxVolFogH = interopFrame.volFog.height;
            } else {
                gRtxActiveVolTex = 0u;
                gRtxActiveVolIsInterop = false;
                gRtxVolFogPtr = nullptr;
                gRtxVolFogW = 0u;
                gRtxVolFogH = 0u;
            }
            gRtxLastFrameZeroCopy = true;
        } else {
            if (!gRtxGlColorTex) glGenTextures(1, &gRtxGlColorTex);
            if (!gRtxGlDepthTex) glGenTextures(1, &gRtxGlDepthTex);
            if (needUploadTex) {
                gRtxActiveVolTex = 0u;
                gRtxActiveVolIsInterop = false;
                gRtxLastFrameZeroCopy = false;
            }
        }

        const uint32_t effColW = needUploadTex ? outColorW : gRtxGlColorW;
        const uint32_t effColH = needUploadTex ? outColorH : gRtxGlColorH;
        GLint colFilter = (doReproject || effColW != static_cast<uint32_t>(vw) || effColH != static_cast<uint32_t>(vh)) ? GL_LINEAR : GL_NEAREST;

        gGl.activeTexture(GL_TEXTURE0);
        glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex0);
        if (usedZeroCopy) {
            glBindTexture(GL_TEXTURE_2D, zcDrawColorTex ? zcDrawColorTex : zcColorTex);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, colFilter);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, colFilter);
        } else if (zcSubFrameTex != 0u) {
            glBindTexture(GL_TEXTURE_2D, zcSubFrameTex);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, colFilter);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, colFilter);
        } else if (needUploadTex && rgba16f && outColorW > 0 && outColorH > 0) {
            glBindTexture(GL_TEXTURE_2D, gRtxGlColorTex);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, colFilter);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, colFilter);
            if (gRtxGlColorW != outColorW || gRtxGlColorH != outColorH || gRtxActiveColorTex != gRtxGlColorTex) {
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
                glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA16F, static_cast<GLsizei>(outColorW), static_cast<GLsizei>(outColorH), 0, GL_RGBA, GL_HALF_FLOAT, rgba16f);
                gRtxGlColorW = outColorW;
                gRtxGlColorH = outColorH;
            } else {
                glTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, static_cast<GLsizei>(outColorW), static_cast<GLsizei>(outColorH), GL_RGBA, GL_HALF_FLOAT, rgba16f);
            }
            gRtxActiveColorTex = gRtxGlColorTex;
        } else {
            GLuint bindCol = gRtxActiveColorTex ? gRtxActiveColorTex : gRtxGlColorTex;
            glBindTexture(GL_TEXTURE_2D, bindCol);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, colFilter);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, colFilter);
        }

        gGl.activeTexture(GL_TEXTURE1);
        glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex1);
        if (usedZeroCopy) {
            glBindTexture(GL_TEXTURE_2D, zcDepthTex);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
        } else if (needUploadTex && depth32f && outDepthW > 0 && outDepthH > 0) {
            glBindTexture(GL_TEXTURE_2D, gRtxGlDepthTex);
            if (gRtxGlDepthW != outDepthW || gRtxGlDepthH != outDepthH || gRtxActiveDepthTex != gRtxGlDepthTex) {
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
                glTexImage2D(GL_TEXTURE_2D, 0, GL_R32F, static_cast<GLsizei>(outDepthW), static_cast<GLsizei>(outDepthH), 0, GL_RED, GL_FLOAT, depth32f);
                gRtxGlDepthW = outDepthW;
                gRtxGlDepthH = outDepthH;
            } else {
                glTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, static_cast<GLsizei>(outDepthW), static_cast<GLsizei>(outDepthH), GL_RED, GL_FLOAT, depth32f);
            }
            gRtxActiveDepthTex = gRtxGlDepthTex;
        } else {
            GLuint bindDep = gRtxActiveDepthTex ? gRtxActiveDepthTex : gRtxGlDepthTex;
            glBindTexture(GL_TEXTURE_2D, bindDep);
        }

        gGl.activeTexture(GL_TEXTURE2);
        glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex2);
        if (gRtxImagerEnabled) {
            if (!gRtxGlImagerLutTex) {
                glGenTextures(1, &gRtxGlImagerLutTex);
                glBindTexture(GL_TEXTURE_2D, gRtxGlImagerLutTex);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
                glTexImage2D(GL_TEXTURE_2D, 0, GL_RGB32F, 256, 1, 0, GL_RGB, GL_FLOAT, gRtxImagerLut);
                gRtxImagerLutDirty = false;
            } else {
                glBindTexture(GL_TEXTURE_2D, gRtxGlImagerLutTex);
                if (gRtxImagerLutDirty) {
                    glTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, 256, 1, GL_RGB, GL_FLOAT, gRtxImagerLut);
                    gRtxImagerLutDirty = false;
                }
            }
        }

        GLint prevBlendSrcRgb = GL_SRC_ALPHA, prevBlendDstRgb = GL_ONE_MINUS_SRC_ALPHA;
        glGetIntegerv(GL_BLEND_SRC_RGB, &prevBlendSrcRgb);
        glGetIntegerv(GL_BLEND_DST_RGB, &prevBlendDstRgb);

        const bool softDofAlpha = gUseRaytracedDofThisFrame && !presentingGenFrameNow && !effDlssAlpha;
        if (softDofAlpha) {
            glEnable(GL_BLEND);
            glBlendFunc(GL_ONE, GL_ONE_MINUS_SRC_ALPHA);
        } else {
            glDisable(GL_BLEND);
        }
        glDisable(GL_CULL_FACE);
        glEnable(GL_DEPTH_TEST);
        glDepthFunc(rtxOwnsAllShaded ? GL_ALWAYS : GL_LEQUAL);
        glDepthMask(GL_TRUE);

        gGl.useProgram(gRtxGlProg);
        gGl.uniform1i(gRtxGlLocColor, 0);
        gGl.uniform1i(gRtxGlLocDepth, 1);
        if (gRtxGlLocImagerLut >= 0) gGl.uniform1i(gRtxGlLocImagerLut, 2);
        if (gRtxGlLocImagerEnable >= 0) gGl.uniform1f(gRtxGlLocImagerEnable, gRtxImagerEnabled ? 1.0f : 0.0f);
        if (gRtxGlLocImagerExposure >= 0) gGl.uniform1f(gRtxGlLocImagerExposure, gRtxImagerExposureMul);
        if (gRtxGlLocImagerParams >= 0) gGl.uniform4f(gRtxGlLocImagerParams, gRtxImagerSat, gRtxImagerContrast, gRtxImagerPivot, 0.0f);
        gGl.uniform2f(
            gRtxGlLocDepthTexel,
            (gRtxGlDepthW > 0u) ? (1.0f / static_cast<float>(gRtxGlDepthW)) : 0.0f,
            (gRtxGlDepthH > 0u) ? (1.0f / static_cast<float>(gRtxGlDepthH)) : 0.0f
        );
        if (gRtxGlLocDepthJitter >= 0) {
            gGl.uniform2f(gRtxGlLocDepthJitter, gRtxGlDepthJitter[0], gRtxGlDepthJitter[1]);
        }
        gGl.uniform1f(gRtxGlLocMixedDepth, rtxOwnsAllShaded ? 0.0f : 1.0f);
        const float alphaFromDepthMode = softDofAlpha
            ? -1.0f
            : ((presentingGenFrameNow && bakedBgThisDraw)
                ? 2.0f
                : (effDlssAlpha ? 1.0f : 0.0f));
        gGl.uniform1f(gRtxGlLocAlphaFromDepth, alphaFromDepthMode);
        if (gRtxGlLocReprojEnable >= 0) {
            gGl.uniform1f(gRtxGlLocReprojEnable, doReproject ? 1.0f : 0.0f);
            if (doReproject) {
                gGl.uniformMatrix4fv(gRtxGlLocCurVP, 1, GL_FALSE, fp.viewProj);
                gGl.uniformMatrix4fv(gRtxGlLocCurInvVP, 1, GL_FALSE, fp.invViewProj);
                gGl.uniformMatrix4fv(gRtxGlLocPrevVP, 1, GL_FALSE, gRtxGlViewProj);
                gGl.uniformMatrix4fv(gRtxGlLocPrevInvVP, 1, GL_FALSE, gRtxGlInvViewProj);
            }
        }
        if (prevScissor) glDisable(GL_SCISSOR_TEST);
        glViewport(ox, oy, vw, vh);
        gGl.bindVertexArray(gRtxGlVao);
        glDrawArrays(GL_TRIANGLES, 0, 3);

        // Restore OpenGL state cleanly
        glViewport(prevViewport[0], prevViewport[1], prevViewport[2], prevViewport[3]);
        if (prevScissor) glEnable(GL_SCISSOR_TEST);
        gGl.bindVertexArray(static_cast<GLuint>(prevVao));
        gGl.useProgram(static_cast<GLuint>(prevProg));
        gGl.activeTexture(GL_TEXTURE2);
        glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex2));
        gGl.activeTexture(GL_TEXTURE1);
        glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex1));
        gGl.activeTexture(GL_TEXTURE0);
        glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex0));
        gGl.activeTexture(static_cast<GLenum>(prevActiveTex));
        glBlendFunc(static_cast<GLenum>(prevBlendSrcRgb), static_cast<GLenum>(prevBlendDstRgb));
        if (prevBlend) glEnable(GL_BLEND); else glDisable(GL_BLEND);
        if (prevDepth) glEnable(GL_DEPTH_TEST); else glDisable(GL_DEPTH_TEST);
        if (prevCull) glEnable(GL_CULL_FACE); else glDisable(GL_CULL_FACE);
        glDepthFunc(static_cast<GLenum>(prevDepthFunc));
        glDepthMask(prevDepthMask);

        if (usedZeroCopy) {
            if (fgBurstHeldZeroCopy) {
                gGlInterop.setFgHold(zcWaitTexs, zcWaitNum);
            } else {
                uint64_t glDone = gRtxEngine.reserveInteropFenceValue();
                if (gRtxActiveVolIsInterop) {
                    gGlInterop.setPendingSignal(glDone, zcWaitTexs, zcWaitNum);
                } else {
                    gGlInterop.signalGlDone(glDone, zcWaitTexs, zcWaitNum);
                }
            }
        } else if (zcSubFrameTex != 0u && !gRtxFgBurst.hasPending()) {
            gGlInterop.flushFgHoldSignal();
        }
        gFrameProf.rtxGlMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tRtxRenderEnd).count();

        // Ensure high-priority DLSS-G sub-frame pump is running during playback, OR schedule progressive refine when idle
        if (isInteractive && isPlaying && !fastFgSubFrame && gRtxFgBurst.hasPending()) {
            int nextMs = static_cast<int>(std::clamp(std::round(gRtxFgBurst.subIntervalMs), 0.0, 45.0));
            char pyBuf[128] = {};
            snprintf(pyBuf, sizeof(pyBuf), "import reatoon.toon_viewport as _tv; _tv._schedule_rtx_fg_present(%d)", nextMs);
            MGlobal::executePythonCommandOnIdle(pyBuf, false);
        } else if (isInteractive && !isPlaying && (doReproject || inFastMotion || useHalfRes || gRtxAsync.isBusy() || gRtxEngine.sampleCount() < gRtxTargetSamples)) {
            const char* cmd = (inFastMotion && !doReproject)
                ? "import reatoon.toon_viewport as _tv; _tv._schedule_rtx_refine(110)"
                : "import reatoon.toon_viewport as _tv; _tv._schedule_rtx_refine(16)";
            MGlobal::executePythonCommandOnIdle(cmd, false);
        }
        return MS::kSuccess;
    }
};

// Post-Shading Real-Time Atmospheric Volumetric Fog Composite Pass:
// Runs AFTER both RtxCompositePass (Arnold PBR) AND ToonSinglePass/MultiShaderToonPass (aiToon),
// blending linear HDR volumetric in-scattering + Beer-Lambert transmittance (dst.rgb = vol.rgb + vol.a * dst.rgb)
// across Arnold meshes, Toon meshes, Lambert meshes, and empty viewport background!
class RtxVolFogPass : public MUserRenderOperation {
public:
    RtxVolFogPass() : MUserRenderOperation("ReaPencil_rtx_vol_fog") {}
    MStatus execute(const MDrawContext& context) override {
        const bool useInteropVol = gRtxActiveVolIsInterop && (gRtxActiveVolTex != 0u);
        if (!gRtxActiveThisFrame || gRtxVolFogW == 0u || gRtxVolFogH == 0u || (!useInteropVol && !gRtxVolFogPtr)) {
            gGlInterop.flushPendingSignal();
            return MS::kSuccess;
        }
        if (context.getSelectionInfo() != nullptr) {
            gGlInterop.flushPendingSignal();
            return MS::kSuccess;
        }
        unsigned int style = context.getDisplayStyle();
        bool isShaded = (style & (MFrameContext::kGouraudShaded | MFrameContext::kFlatShaded | MFrameContext::kTextured)) != 0;
        if (!isShaded) {
            gGlInterop.flushPendingSignal();
            return MS::kSuccess;
        }
        if (!ensureRtxVolFogGlPipeline()) {
            gGlInterop.flushPendingSignal();
            return MS::kSuccess;
        }

        int ox = 0, oy = 0, vw = 0, vh = 0;
        context.getViewportDimensions(ox, oy, vw, vh);
        if (vw <= 0 || vh <= 0) {
            gGlInterop.flushPendingSignal();
            return MS::kSuccess;
        }

        GLint prevProg = 0, prevVao = 0, prevActiveTex = 0, prevTex0 = 0;
        GLint prevViewport[4] = { ox, oy, vw, vh };
        GLint prevBlendSrcRgb = GL_ONE, prevBlendDstRgb = GL_ZERO;
        GLboolean prevBlend = glIsEnabled(GL_BLEND);
        GLboolean prevDepth = glIsEnabled(GL_DEPTH_TEST);
        GLboolean prevCull = glIsEnabled(GL_CULL_FACE);
        GLboolean prevScissor = glIsEnabled(GL_SCISSOR_TEST);
        GLboolean prevDepthMask = GL_TRUE;
        GLboolean prevColorMask[4] = {GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE};
        glGetIntegerv(GL_CURRENT_PROGRAM, &prevProg);
        glGetIntegerv(GL_VERTEX_ARRAY_BINDING, &prevVao);
        glGetIntegerv(GL_ACTIVE_TEXTURE, &prevActiveTex);
        glGetIntegerv(GL_VIEWPORT, prevViewport);
        glGetIntegerv(GL_BLEND_SRC, &prevBlendSrcRgb);
        glGetIntegerv(GL_BLEND_DST, &prevBlendDstRgb);
        glGetBooleanv(GL_DEPTH_WRITEMASK, &prevDepthMask);
        glGetBooleanv(GL_COLOR_WRITEMASK, prevColorMask);

        gGl.activeTexture(GL_TEXTURE0);
        glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex0);
        if (useInteropVol) {
            glBindTexture(GL_TEXTURE_2D, gRtxActiveVolTex);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR);
        } else {
            if (!gRtxGlVolFogTex) glGenTextures(1, &gRtxGlVolFogTex);
            glBindTexture(GL_TEXTURE_2D, gRtxGlVolFogTex);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR);
            if (gRtxGlVolFogW != gRtxVolFogW || gRtxGlVolFogH != gRtxVolFogH) {
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
                glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA16F, static_cast<GLsizei>(gRtxVolFogW), static_cast<GLsizei>(gRtxVolFogH), 0, GL_RGBA, GL_HALF_FLOAT, gRtxVolFogPtr);
                gRtxGlVolFogW = gRtxVolFogW;
                gRtxGlVolFogH = gRtxVolFogH;
            } else {
                glTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, static_cast<GLsizei>(gRtxVolFogW), static_cast<GLsizei>(gRtxVolFogH), GL_RGBA, GL_HALF_FLOAT, gRtxVolFogPtr);
            }
        }

        if (prevScissor) glDisable(GL_SCISSOR_TEST);
        glViewport(ox, oy, vw, vh);
        glDisable(GL_DEPTH_TEST);
        glDisable(GL_CULL_FACE);
        glDepthMask(GL_FALSE);
        glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_FALSE);
        glEnable(GL_BLEND);
        glBlendFunc(GL_ONE, GL_SRC_ALPHA);

        gGl.useProgram(gRtxGlVolFogProg);
        gGl.uniform1i(gRtxGlVolFogLocTex, 0);
        gGl.bindVertexArray(gRtxGlVao);
        glDrawArrays(GL_TRIANGLES, 0, 3);

        glViewport(prevViewport[0], prevViewport[1], prevViewport[2], prevViewport[3]);
        if (prevScissor) glEnable(GL_SCISSOR_TEST);
        gGl.bindVertexArray(static_cast<GLuint>(prevVao));
        gGl.useProgram(static_cast<GLuint>(prevProg));
        glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex0));
        gGl.activeTexture(static_cast<GLenum>(prevActiveTex));
        glBlendFunc(static_cast<GLenum>(prevBlendSrcRgb), static_cast<GLenum>(prevBlendDstRgb));
        if (prevBlend) glEnable(GL_BLEND); else glDisable(GL_BLEND);
        if (prevDepth) glEnable(GL_DEPTH_TEST); else glDisable(GL_DEPTH_TEST);
        if (prevCull) glEnable(GL_CULL_FACE); else glDisable(GL_CULL_FACE);
        glDepthMask(prevDepthMask);
        glColorMask(prevColorMask[0], prevColorMask[1], prevColorMask[2], prevColorMask[3]);
        if (useInteropVol) {
            gGlInterop.flushPendingSignal();
        }
        return MS::kSuccess;
    }
};

// Physically-Based GPU Bokeh Camera Depth of Field Pass (zero CPU readback, full MSAA support):
// Runs AFTER all 3D shaded passes (RTX + aiToon + non-toon + VolFog + AlphaDepth) and BEFORE
// FullViewportFgPass / ImagePlane / SelectionWire / Overlay / HUD so toon characters, RTX backgrounds,
// and standard VP2 meshes share unified physically-matched Bokeh DOF while UI/HUD remain razor-sharp!
class CameraDofPass : public MUserRenderOperation {
public:
    CameraDofPass() : MUserRenderOperation("ReaPencil_camera_dof") {}
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }

    MStatus execute(const MDrawContext& context) override {
        if (context.getSelectionInfo() != nullptr) return MS::kSuccess;
        if (!gUsePostDofThisFrame || !gFrameDof.enabled || gRtxCamIsOrtho) return MS::kSuccess;
        if (gFrameDof.apertureRadius <= 1e-5f || gFrameDof.focusDist <= 1e-4f) return MS::kSuccess;
        if (!ensureCameraDofGlPipeline()) {
            gDofDiagStr = "pipeFail:" + gLastError;
            return MS::kSuccess;
        }
        if (!gGl.genFramebuffers || !gGl.bindFramebuffer || !gGl.framebufferTexture2D || !gGl.blitFramebuffer) {
            gDofDiagStr = "noFboApi";
            return MS::kSuccess;
        }

        int ox = 0, oy = 0, vw = 0, vh = 0;
        context.getViewportDimensions(ox, oy, vw, vh);
        if (vw < 32 || vh < 32) return MS::kSuccess;
        const uint32_t uw = static_cast<uint32_t>(vw);
        const uint32_t uh = static_cast<uint32_t>(vh);

        MStatus stProj;
        MMatrix projMtx = context.getMatrix(MFrameContext::kProjectionMtx, &stProj);
        if (!stProj) return MS::kSuccess;
        const float proj22 = static_cast<float>(projMtx(2, 2));
        const float proj32 = static_cast<float>(projMtx(3, 2));
        const float tanHalfFovY = std::tan(std::clamp(gRtxCamFovY, 0.02f, 3.0f) * 0.5f);
        if (tanHalfFovY <= 1e-5f) return MS::kSuccess;

        // Exact physical thin-lens CoC scale in pixels (matches rtx_pathtracer.hlsl thin-lens ray jitter!):
        //   cocPx = (vh / (2 * tan(fovY / 2))) * apertureRadius * (1/focusDist - 1/z)
        const float cocScalePx = (static_cast<float>(vh) / (2.0f * tanHalfFovY)) * gFrameDof.apertureRadius;
        const float maxCocPx = std::clamp(static_cast<float>(vh) * 0.045f, 16.0f, 44.0f);

        // Save OpenGL state cleanly
        GLint prevProg = 0, prevVao = 0, prevActiveTex = 0, prevTex0 = 0, prevTex1 = 0, prevTex2 = 0;
        GLint prevReadFbo = 0, prevDrawFbo = 0;
        GLint prevViewport[4] = { 0, 0, vw, vh };
        GLboolean prevBlend = glIsEnabled(GL_BLEND);
        GLboolean prevDepth = glIsEnabled(GL_DEPTH_TEST);
        GLboolean prevCull = glIsEnabled(GL_CULL_FACE);
        GLboolean prevScissor = glIsEnabled(GL_SCISSOR_TEST);
        GLboolean prevSrgb = glIsEnabled(GL_FRAMEBUFFER_SRGB);
        GLboolean prevDepthMask = GL_TRUE;
        GLboolean prevColorMask[4] = { GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE };
        glGetIntegerv(GL_CURRENT_PROGRAM, &prevProg);
        glGetIntegerv(GL_VERTEX_ARRAY_BINDING, &prevVao);
        glGetIntegerv(GL_ACTIVE_TEXTURE, &prevActiveTex);
        glGetIntegerv(GL_READ_FRAMEBUFFER_BINDING, &prevReadFbo);
        glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &prevDrawFbo);
        glGetIntegerv(GL_VIEWPORT, prevViewport);
        glGetBooleanv(GL_DEPTH_WRITEMASK, &prevDepthMask);
        glGetBooleanv(GL_COLOR_WRITEMASK, prevColorMask);

        auto restoreAll = [&]() {
            gGl.bindFramebuffer(GL_READ_FRAMEBUFFER, static_cast<GLuint>(prevReadFbo));
            gGl.bindFramebuffer(GL_DRAW_FRAMEBUFFER, static_cast<GLuint>(prevDrawFbo));
            glViewport(prevViewport[0], prevViewport[1], prevViewport[2], prevViewport[3]);
            gGl.bindVertexArray(static_cast<GLuint>(prevVao));
            gGl.useProgram(static_cast<GLuint>(prevProg));
            gGl.activeTexture(GL_TEXTURE2);
            glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex2));
            gGl.activeTexture(GL_TEXTURE1);
            glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex1));
            gGl.activeTexture(GL_TEXTURE0);
            glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex0));
            gGl.activeTexture(static_cast<GLenum>(prevActiveTex));
            if (prevSrgb) glEnable(GL_FRAMEBUFFER_SRGB); else glDisable(GL_FRAMEBUFFER_SRGB);
            if (prevScissor) glEnable(GL_SCISSOR_TEST); else glDisable(GL_SCISSOR_TEST);
            if (prevBlend) glEnable(GL_BLEND); else glDisable(GL_BLEND);
            if (prevDepth) glEnable(GL_DEPTH_TEST); else glDisable(GL_DEPTH_TEST);
            if (prevCull) glEnable(GL_CULL_FACE); else glDisable(GL_CULL_FACE);
            glDepthMask(prevDepthMask);
            glColorMask(prevColorMask[0], prevColorMask[1], prevColorMask[2], prevColorMask[3]);
        };

        gGl.activeTexture(GL_TEXTURE0);
        glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex0);
        gGl.activeTexture(GL_TEXTURE1);
        glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex1);
        gGl.activeTexture(GL_TEXTURE2);
        glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex2);

        // Query exact source depth internal format so glBlitFramebuffer(DEPTH) succeeds on both MSAA and non-MSAA FBOs!
        GLint srcDepthFmt = GL_DEPTH24_STENCIL8;
        if (prevReadFbo != 0 && gGl.getFramebufferAttachmentParameteriv) {
            while (glGetError() != GL_NO_ERROR) {}
            GLint objType = 0, objName = 0;
            gGl.getFramebufferAttachmentParameteriv(GL_READ_FRAMEBUFFER, GL_DEPTH_ATTACHMENT, GL_FRAMEBUFFER_ATTACHMENT_OBJECT_TYPE, &objType);
            gGl.getFramebufferAttachmentParameteriv(GL_READ_FRAMEBUFFER, GL_DEPTH_ATTACHMENT, GL_FRAMEBUFFER_ATTACHMENT_OBJECT_NAME, &objName);
            if (objType == GL_RENDERBUFFER && objName != 0 && gGl.bindRenderbuffer && gGl.getRenderbufferParameteriv) {
                GLint prevRbo = 0;
                glGetIntegerv(GL_RENDERBUFFER_BINDING, &prevRbo);
                gGl.bindRenderbuffer(GL_RENDERBUFFER, static_cast<GLuint>(objName));
                GLint qFmt = 0;
                gGl.getRenderbufferParameteriv(GL_RENDERBUFFER, GL_RENDERBUFFER_INTERNAL_FORMAT, &qFmt);
                gGl.bindRenderbuffer(GL_RENDERBUFFER, static_cast<GLuint>(prevRbo));
                if (qFmt != 0) srcDepthFmt = qFmt;
            } else if (objType == GL_TEXTURE && objName != 0) {
                GLint sampleBufs = 0;
                glGetIntegerv(GL_SAMPLE_BUFFERS, &sampleBufs);
                GLint qFmt = 0;
                if (sampleBufs > 0) {
                    GLint prevTexMs = 0;
                    glGetIntegerv(GL_TEXTURE_BINDING_2D_MULTISAMPLE, &prevTexMs);
                    glBindTexture(GL_TEXTURE_2D_MULTISAMPLE, static_cast<GLuint>(objName));
                    glGetTexLevelParameteriv(GL_TEXTURE_2D_MULTISAMPLE, 0, GL_TEXTURE_INTERNAL_FORMAT, &qFmt);
                    glBindTexture(GL_TEXTURE_2D_MULTISAMPLE, static_cast<GLuint>(prevTexMs));
                } else {
                    gGl.activeTexture(GL_TEXTURE0);
                    glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(objName));
                    glGetTexLevelParameteriv(GL_TEXTURE_2D, 0, GL_TEXTURE_INTERNAL_FORMAT, &qFmt);
                    glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex0));
                }
                if (qFmt != 0) srcDepthFmt = qFmt;
            }
            while (glGetError() != GL_NO_ERROR) {}
        }

        auto ensureSrcFbo = [&](GLint depthFmt) {
            if (!gDofSrcFbo) gGl.genFramebuffers(1, &gDofSrcFbo);
            if (!gDofSrcColorTex) glGenTextures(1, &gDofSrcColorTex);
            if (!gDofSrcDepthTex) glGenTextures(1, &gDofSrcDepthTex);
            if (gDofSrcW == uw && gDofSrcH == uh && gDofSrcDepthFmt == depthFmt) return;
            gGl.activeTexture(GL_TEXTURE0);
            glBindTexture(GL_TEXTURE_2D, gDofSrcColorTex);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
            glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA16F, vw, vh, 0, GL_RGBA, GL_HALF_FLOAT, nullptr);

            glBindTexture(GL_TEXTURE_2D, gDofSrcDepthTex);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
            GLenum depthAttach = GL_DEPTH_ATTACHMENT;
            if (depthFmt == GL_DEPTH24_STENCIL8) {
                glTexImage2D(GL_TEXTURE_2D, 0, GL_DEPTH24_STENCIL8, vw, vh, 0, GL_DEPTH_STENCIL, GL_UNSIGNED_INT_24_8, nullptr);
                depthAttach = GL_DEPTH_STENCIL_ATTACHMENT;
            } else if (depthFmt == GL_DEPTH32F_STENCIL8) {
                glTexImage2D(GL_TEXTURE_2D, 0, GL_DEPTH32F_STENCIL8, vw, vh, 0, GL_DEPTH_STENCIL, GL_FLOAT_32_UNSIGNED_INT_24_8_REV, nullptr);
                depthAttach = GL_DEPTH_STENCIL_ATTACHMENT;
            } else {
                glTexImage2D(GL_TEXTURE_2D, 0, depthFmt, vw, vh, 0, GL_DEPTH_COMPONENT, GL_FLOAT, nullptr);
                depthAttach = GL_DEPTH_ATTACHMENT;
            }
            gGl.bindFramebuffer(GL_FRAMEBUFFER, gDofSrcFbo);
            gGl.framebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, gDofSrcColorTex, 0);
            gGl.framebufferTexture2D(GL_FRAMEBUFFER, GL_DEPTH_STENCIL_ATTACHMENT, GL_TEXTURE_2D, 0, 0);
            gGl.framebufferTexture2D(GL_FRAMEBUFFER, depthAttach, GL_TEXTURE_2D, gDofSrcDepthTex, 0);
            gDofSrcW = uw;
            gDofSrcH = uh;
            gDofSrcDepthFmt = depthFmt;
        };

        ensureSrcFbo(srcDepthFmt);

        const uint32_t cocW = std::max(uw / 2u, 16u);
        const uint32_t cocH = std::max(uh / 2u, 16u);
        if (!gDofCocFbo) gGl.genFramebuffers(1, &gDofCocFbo);
        if (!gDofCocTex) glGenTextures(1, &gDofCocTex);
        if (gDofCocW != cocW || gDofCocH != cocH) {
            gGl.activeTexture(GL_TEXTURE0);
            glBindTexture(GL_TEXTURE_2D, gDofCocTex);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
            glTexImage2D(GL_TEXTURE_2D, 0, GL_RG16F, static_cast<GLsizei>(cocW), static_cast<GLsizei>(cocH), 0, GL_RG, GL_HALF_FLOAT, nullptr);
            gGl.bindFramebuffer(GL_FRAMEBUFFER, gDofCocFbo);
            gGl.framebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, gDofCocTex, 0);
            gDofCocW = cocW;
            gDofCocH = cocH;
        }

        if (prevScissor) glDisable(GL_SCISSOR_TEST);
        if (prevSrgb) glDisable(GL_FRAMEBUFFER_SRGB);

        // GPU-only copy/resolve active viewport color & depth into gDofSrcFbo (zero CPU readback!)
        while (glGetError() != GL_NO_ERROR) {}
        gGl.bindFramebuffer(GL_READ_FRAMEBUFFER, static_cast<GLuint>(prevReadFbo));
        gGl.bindFramebuffer(GL_DRAW_FRAMEBUFFER, gDofSrcFbo);
        gGl.blitFramebuffer(ox, oy, ox + vw, oy + vh, 0, 0, vw, vh, GL_COLOR_BUFFER_BIT, GL_NEAREST);
        GLenum colErr = glGetError();
        gGl.blitFramebuffer(ox, oy, ox + vw, oy + vh, 0, 0, vw, vh, GL_DEPTH_BUFFER_BIT, GL_NEAREST);
        GLenum depErr = glGetError();
        if (depErr != GL_NO_ERROR && srcDepthFmt != GL_DEPTH_COMPONENT32F) {
            ensureSrcFbo(GL_DEPTH_COMPONENT32F);
            gGl.bindFramebuffer(GL_READ_FRAMEBUFFER, static_cast<GLuint>(prevReadFbo));
            gGl.bindFramebuffer(GL_DRAW_FRAMEBUFFER, gDofSrcFbo);
            gGl.blitFramebuffer(ox, oy, ox + vw, oy + vh, 0, 0, vw, vh, GL_DEPTH_BUFFER_BIT, GL_NEAREST);
            depErr = glGetError();
        }
        if (colErr != GL_NO_ERROR || depErr != GL_NO_ERROR) {
            char db[160] = {};
            snprintf(db, sizeof(db), "blitFail rfbo=%d dfmt=0x%X cerr=%u derr=%u",
                     static_cast<int>(prevReadFbo), static_cast<unsigned>(srcDepthFmt),
                     static_cast<unsigned>(colErr), static_cast<unsigned>(depErr));
            gDofDiagStr = db;
            restoreAll();
            return MS::kSuccess;
        }

        glDisable(GL_BLEND);
        glDisable(GL_DEPTH_TEST);
        glDisable(GL_CULL_FACE);
        glDepthMask(GL_FALSE);
        glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);

        const float texelX = 1.0f / static_cast<float>(vw);
        const float texelY = 1.0f / static_cast<float>(vh);

        // Pass 1: Half-res CoC + foreground near-field dilation envelope
        gGl.bindFramebuffer(GL_FRAMEBUFFER, gDofCocFbo);
        glViewport(0, 0, static_cast<GLsizei>(cocW), static_cast<GLsizei>(cocH));
        gGl.activeTexture(GL_TEXTURE0);
        glBindTexture(GL_TEXTURE_2D, gDofSrcDepthTex);
        gGl.useProgram(gDofCocProg);
        gGl.uniform1i(gDofCocLocDepth, 0);
        gGl.uniform2f(gDofCocLocProjZ, proj22, proj32);
        gGl.uniform4f(gDofCocLocDofParams, gFrameDof.focusDist, cocScalePx, maxCocPx, gFrameDof.aspectRatio);
        gGl.uniform2f(gDofCocLocTexelSize, texelX, texelY);
        gGl.bindVertexArray(gRtxGlVao);
        glDrawArrays(GL_TRIANGLES, 0, 3);

        // Pass 2: Full-res Physically-Based Bokeh Gather directly back into Maya's active viewport FBO!
        gGl.bindFramebuffer(GL_READ_FRAMEBUFFER, static_cast<GLuint>(prevReadFbo));
        gGl.bindFramebuffer(GL_DRAW_FRAMEBUFFER, static_cast<GLuint>(prevDrawFbo));
        glViewport(ox, oy, vw, vh);
        gGl.activeTexture(GL_TEXTURE0);
        glBindTexture(GL_TEXTURE_2D, gDofSrcColorTex);
        gGl.activeTexture(GL_TEXTURE1);
        glBindTexture(GL_TEXTURE_2D, gDofSrcDepthTex);
        gGl.activeTexture(GL_TEXTURE2);
        glBindTexture(GL_TEXTURE_2D, gDofCocTex);
        gGl.useProgram(gDofGatherProg);
        gGl.uniform1i(gDofLocColor, 0);
        gGl.uniform1i(gDofLocDepth, 1);
        gGl.uniform1i(gDofLocCoc, 2);
        gGl.uniform2f(gDofLocProjZ, proj22, proj32);
        gGl.uniform4f(gDofLocDofParams, gFrameDof.focusDist, cocScalePx, maxCocPx, gFrameDof.aspectRatio);
        gGl.uniform4f(gDofLocBokehShape, static_cast<float>(gFrameDof.blades), gFrameDof.rotationRad, gFrameDof.curvature, 0.0f);
        gGl.uniform2f(gDofLocTexelSize, texelX, texelY);
        gGl.bindVertexArray(gRtxGlVao);
        glDrawArrays(GL_TRIANGLES, 0, 3);

        {
            char db[192] = {};
            snprintf(db, sizeof(db), "ok %dx%d rfbo=%d dfmt=0x%X p22=%.4f p32=%.4f cocS=%.1f maxC=%.1f",
                     vw, vh, static_cast<int>(prevReadFbo), static_cast<unsigned>(srcDepthFmt),
                     proj22, proj32, cocScalePx, maxCocPx);
            gDofDiagStr = db;
        }

        restoreAll();
        return MS::kSuccess;
    }
};

// Game-Engine Real-Time HDR Post-Processing Pass (Zero CPU readback, Full MSAA & HDR RGBA16F support):
// Runs AFTER all 3D shaded passes + CameraDofPass and BEFORE FullViewportFgPass / ImagePlane / SelectionWire / Overlay / HUD!
class PostProcessPass : public MUserRenderOperation {
public:
    PostProcessPass() : MUserRenderOperation("ReaPencil_post_process") {}
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }

    MStatus execute(const MDrawContext& context) override {
        if (context.getSelectionInfo() != nullptr) return MS::kSuccess;
        if (!gPostProcess.enabled) return MS::kSuccess;
        if (!ensurePostProcessGlPipeline()) {
            gPostDiagStr = "pipeFail:" + gLastError;
            return MS::kSuccess;
        }
        if (!gGl.genFramebuffers || !gGl.bindFramebuffer || !gGl.framebufferTexture2D || !gGl.blitFramebuffer) {
            gPostDiagStr = "noFboApi";
            return MS::kSuccess;
        }

        int ox = 0, oy = 0, vw = 0, vh = 0;
        context.getViewportDimensions(ox, oy, vw, vh);
        if (vw < 32 || vh < 32) return MS::kSuccess;
        const uint32_t uw = static_cast<uint32_t>(vw);
        const uint32_t uh = static_cast<uint32_t>(vh);

        // Save OpenGL state cleanly
        GLint prevProg = 0, prevVao = 0, prevActiveTex = 0, prevTex0 = 0, prevTex1 = 0, prevTex2 = 0;
        GLint prevReadFbo = 0, prevDrawFbo = 0;
        GLint prevViewport[4] = { 0, 0, vw, vh };
        GLint prevBlendSrcRgb = GL_SRC_ALPHA, prevBlendDstRgb = GL_ONE_MINUS_SRC_ALPHA;
        GLboolean prevBlend = glIsEnabled(GL_BLEND);
        GLboolean prevDepth = glIsEnabled(GL_DEPTH_TEST);
        GLboolean prevCull = glIsEnabled(GL_CULL_FACE);
        GLboolean prevScissor = glIsEnabled(GL_SCISSOR_TEST);
        GLboolean prevSrgb = glIsEnabled(GL_FRAMEBUFFER_SRGB);
        GLboolean prevDepthMask = GL_TRUE;
        GLboolean prevColorMask[4] = { GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE };
        glGetIntegerv(GL_CURRENT_PROGRAM, &prevProg);
        glGetIntegerv(GL_VERTEX_ARRAY_BINDING, &prevVao);
        glGetIntegerv(GL_ACTIVE_TEXTURE, &prevActiveTex);
        glGetIntegerv(GL_READ_FRAMEBUFFER_BINDING, &prevReadFbo);
        glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &prevDrawFbo);
        glGetIntegerv(GL_VIEWPORT, prevViewport);
        glGetIntegerv(GL_BLEND_SRC_RGB, &prevBlendSrcRgb);
        glGetIntegerv(GL_BLEND_DST_RGB, &prevBlendDstRgb);
        glGetBooleanv(GL_DEPTH_WRITEMASK, &prevDepthMask);
        glGetBooleanv(GL_COLOR_WRITEMASK, prevColorMask);

        gGl.activeTexture(GL_TEXTURE0);
        glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex0);
        gGl.activeTexture(GL_TEXTURE1);
        glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex1);
        gGl.activeTexture(GL_TEXTURE2);
        glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex2);

        auto restoreAll = [&]() {
            gGl.bindFramebuffer(GL_READ_FRAMEBUFFER, static_cast<GLuint>(prevReadFbo));
            gGl.bindFramebuffer(GL_DRAW_FRAMEBUFFER, static_cast<GLuint>(prevDrawFbo));
            glViewport(prevViewport[0], prevViewport[1], prevViewport[2], prevViewport[3]);
            gGl.bindVertexArray(static_cast<GLuint>(prevVao));
            gGl.useProgram(static_cast<GLuint>(prevProg));
            gGl.activeTexture(GL_TEXTURE2);
            glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex2));
            gGl.activeTexture(GL_TEXTURE1);
            glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex1));
            gGl.activeTexture(GL_TEXTURE0);
            glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex0));
            gGl.activeTexture(static_cast<GLenum>(prevActiveTex));
            glBlendFunc(static_cast<GLenum>(prevBlendSrcRgb), static_cast<GLenum>(prevBlendDstRgb));
            if (prevSrgb) glEnable(GL_FRAMEBUFFER_SRGB); else glDisable(GL_FRAMEBUFFER_SRGB);
            if (prevScissor) glEnable(GL_SCISSOR_TEST); else glDisable(GL_SCISSOR_TEST);
            if (prevBlend) glEnable(GL_BLEND); else glDisable(GL_BLEND);
            if (prevDepth) glEnable(GL_DEPTH_TEST); else glDisable(GL_DEPTH_TEST);
            if (prevCull) glEnable(GL_CULL_FACE); else glDisable(GL_CULL_FACE);
            glDepthMask(prevDepthMask);
            glColorMask(prevColorMask[0], prevColorMask[1], prevColorMask[2], prevColorMask[3]);
        };

        bool fogActive = (gPostProcess.fogEnabled != 0) &&
                         (gPostProcess.fogDensity > 1e-5f || gPostProcess.fogAffectBackground > 1e-4f);

        // Query exact source depth internal format when depth fog is enabled (supports both non-MSAA & MSAA 8x!)
        GLint srcDepthFmt = GL_DEPTH24_STENCIL8;
        if (fogActive && prevReadFbo != 0 && gGl.getFramebufferAttachmentParameteriv) {
            while (glGetError() != GL_NO_ERROR) {}
            GLint objType = 0, objName = 0;
            gGl.getFramebufferAttachmentParameteriv(GL_READ_FRAMEBUFFER, GL_DEPTH_ATTACHMENT, GL_FRAMEBUFFER_ATTACHMENT_OBJECT_TYPE, &objType);
            gGl.getFramebufferAttachmentParameteriv(GL_READ_FRAMEBUFFER, GL_DEPTH_ATTACHMENT, GL_FRAMEBUFFER_ATTACHMENT_OBJECT_NAME, &objName);
            if (objType == GL_RENDERBUFFER && objName != 0 && gGl.bindRenderbuffer && gGl.getRenderbufferParameteriv) {
                GLint prevRbo = 0;
                glGetIntegerv(GL_RENDERBUFFER_BINDING, &prevRbo);
                gGl.bindRenderbuffer(GL_RENDERBUFFER, static_cast<GLuint>(objName));
                GLint qFmt = 0;
                gGl.getRenderbufferParameteriv(GL_RENDERBUFFER, GL_RENDERBUFFER_INTERNAL_FORMAT, &qFmt);
                gGl.bindRenderbuffer(GL_RENDERBUFFER, static_cast<GLuint>(prevRbo));
                if (qFmt != 0) srcDepthFmt = qFmt;
            } else if (objType == GL_TEXTURE && objName != 0) {
                GLint sampleBufs = 0;
                glGetIntegerv(GL_SAMPLE_BUFFERS, &sampleBufs);
                GLint qFmt = 0;
                if (sampleBufs > 0) {
                    GLint prevTexMs = 0;
                    glGetIntegerv(GL_TEXTURE_BINDING_2D_MULTISAMPLE, &prevTexMs);
                    glBindTexture(GL_TEXTURE_2D_MULTISAMPLE, static_cast<GLuint>(objName));
                    glGetTexLevelParameteriv(GL_TEXTURE_2D_MULTISAMPLE, 0, GL_TEXTURE_INTERNAL_FORMAT, &qFmt);
                    glBindTexture(GL_TEXTURE_2D_MULTISAMPLE, static_cast<GLuint>(prevTexMs));
                } else {
                    gGl.activeTexture(GL_TEXTURE0);
                    glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(objName));
                    glGetTexLevelParameteriv(GL_TEXTURE_2D, 0, GL_TEXTURE_INTERNAL_FORMAT, &qFmt);
                    glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex0));
                }
                if (qFmt != 0) srcDepthFmt = qFmt;
            }
            while (glGetError() != GL_NO_ERROR) {}
        }

        // Allocate/resize full-res HDR source resolve texture (+ depth texture when fog is active)
        auto ensurePostSrcFbo = [&](bool needDepth, GLint depthFmt) {
            if (!gPostSrcFbo) gGl.genFramebuffers(1, &gPostSrcFbo);
            if (!gPostSrcColorTex) glGenTextures(1, &gPostSrcColorTex);
            const bool sizeChanged = (gPostSrcW != uw || gPostSrcH != uh);
            if (sizeChanged) {
                gGl.activeTexture(GL_TEXTURE0);
                glBindTexture(GL_TEXTURE_2D, gPostSrcColorTex);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
                glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA16F, vw, vh, 0, GL_RGBA, GL_HALF_FLOAT, nullptr);
                gGl.bindFramebuffer(GL_FRAMEBUFFER, gPostSrcFbo);
                gGl.framebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, gPostSrcColorTex, 0);
                gPostSrcW = uw;
                gPostSrcH = uh;
                gPostSrcDepthFmt = 0;
            }
            if (needDepth && (gPostSrcDepthFmt != depthFmt || !gPostSrcDepthTex)) {
                if (!gPostSrcDepthTex) glGenTextures(1, &gPostSrcDepthTex);
                gGl.activeTexture(GL_TEXTURE0);
                glBindTexture(GL_TEXTURE_2D, gPostSrcDepthTex);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
                GLenum depthAttach = GL_DEPTH_ATTACHMENT;
                if (depthFmt == GL_DEPTH24_STENCIL8) {
                    glTexImage2D(GL_TEXTURE_2D, 0, GL_DEPTH24_STENCIL8, vw, vh, 0, GL_DEPTH_STENCIL, GL_UNSIGNED_INT_24_8, nullptr);
                    depthAttach = GL_DEPTH_STENCIL_ATTACHMENT;
                } else if (depthFmt == GL_DEPTH32F_STENCIL8) {
                    glTexImage2D(GL_TEXTURE_2D, 0, GL_DEPTH32F_STENCIL8, vw, vh, 0, GL_DEPTH_STENCIL, GL_FLOAT_32_UNSIGNED_INT_24_8_REV, nullptr);
                    depthAttach = GL_DEPTH_STENCIL_ATTACHMENT;
                } else {
                    glTexImage2D(GL_TEXTURE_2D, 0, depthFmt, vw, vh, 0, GL_DEPTH_COMPONENT, GL_FLOAT, nullptr);
                    depthAttach = GL_DEPTH_ATTACHMENT;
                }
                gGl.bindFramebuffer(GL_FRAMEBUFFER, gPostSrcFbo);
                gGl.framebufferTexture2D(GL_FRAMEBUFFER, GL_DEPTH_STENCIL_ATTACHMENT, GL_TEXTURE_2D, 0, 0);
                gGl.framebufferTexture2D(GL_FRAMEBUFFER, depthAttach, GL_TEXTURE_2D, gPostSrcDepthTex, 0);
                gPostSrcDepthFmt = depthFmt;
            }
        };
        ensurePostSrcFbo(fogActive, srcDepthFmt);

        if (prevScissor) glDisable(GL_SCISSOR_TEST);
        if (prevSrgb) glDisable(GL_FRAMEBUFFER_SRGB);

        // GPU-only color (+ optional depth) resolve/copy from Maya viewport FBO (works identically on non-MSAA & MSAA 8x!)
        while (glGetError() != GL_NO_ERROR) {}
        gGl.bindFramebuffer(GL_READ_FRAMEBUFFER, static_cast<GLuint>(prevReadFbo));
        gGl.bindFramebuffer(GL_DRAW_FRAMEBUFFER, gPostSrcFbo);
        gGl.blitFramebuffer(ox, oy, ox + vw, oy + vh, 0, 0, vw, vh, GL_COLOR_BUFFER_BIT, GL_NEAREST);
        GLenum blitErr = glGetError();
        if (blitErr != GL_NO_ERROR) {
            char db[96] = {};
            snprintf(db, sizeof(db), "blitFail cerr=%u", static_cast<unsigned>(blitErr));
            gPostDiagStr = db;
            restoreAll();
            return MS::kSuccess;
        }

        float invVpMat[16] = {
            1.0f, 0.0f, 0.0f, 0.0f,
            0.0f, 1.0f, 0.0f, 0.0f,
            0.0f, 0.0f, 1.0f, 0.0f,
            0.0f, 0.0f, 0.0f, 1.0f
        };
        float camPosW[3] = { 0.0f, 0.0f, 0.0f };
        if (fogActive) {
            gGl.blitFramebuffer(ox, oy, ox + vw, oy + vh, 0, 0, vw, vh, GL_DEPTH_BUFFER_BIT, GL_NEAREST);
            GLenum depErr = glGetError();
            if (depErr != GL_NO_ERROR && srcDepthFmt != GL_DEPTH_COMPONENT32F) {
                ensurePostSrcFbo(true, GL_DEPTH_COMPONENT32F);
                gGl.bindFramebuffer(GL_READ_FRAMEBUFFER, static_cast<GLuint>(prevReadFbo));
                gGl.bindFramebuffer(GL_DRAW_FRAMEBUFFER, gPostSrcFbo);
                gGl.blitFramebuffer(ox, oy, ox + vw, oy + vh, 0, 0, vw, vh, GL_DEPTH_BUFFER_BIT, GL_NEAREST);
                depErr = glGetError();
            }
            if (depErr != GL_NO_ERROR) {
                fogActive = false;
            } else {
                MStatus stVp, stV;
                MMatrix vpMtx = context.getMatrix(MFrameContext::kViewProjMtx, &stVp);
                MMatrix vMtx = context.getMatrix(MFrameContext::kViewMtx, &stV);
                if (stVp && stV) {
                    MMatrix invVp = vpMtx.inverse();
                    MMatrix invV = vMtx.inverse();
                    for (int r = 0; r < 4; ++r) {
                        for (int c = 0; c < 4; ++c) {
                            invVpMat[r * 4 + c] = static_cast<float>(invVp(r, c));
                        }
                    }
                    camPosW[0] = static_cast<float>(invV(3, 0));
                    camPosW[1] = static_cast<float>(invV(3, 1));
                    camPosW[2] = static_cast<float>(invV(3, 2));
                } else {
                    fogActive = false;
                }
            }
        }

        glDisable(GL_DEPTH_TEST);
        glDisable(GL_CULL_FACE);
        glDepthMask(GL_FALSE);
        glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);

        const bool bloomActive = (gPostProcess.bloomEnabled != 0) && (gPostProcess.bloomIntensity > 1e-4f);
        if (bloomActive) {
            // Allocate/resize 5-level HDR Bloom pyramid (w/2 .. w/32)
            uint32_t mw = std::max(uw / 2u, 4u);
            uint32_t mh = std::max(uh / 2u, 4u);
            for (int mi = 0; mi < kPostBloomMips; ++mi) {
                if (!gPostBloomFbo[mi]) gGl.genFramebuffers(1, &gPostBloomFbo[mi]);
                if (!gPostBloomTex[mi]) glGenTextures(1, &gPostBloomTex[mi]);
                if (gPostBloomW[mi] != mw || gPostBloomH[mi] != mh) {
                    gGl.activeTexture(GL_TEXTURE0);
                    glBindTexture(GL_TEXTURE_2D, gPostBloomTex[mi]);
                    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
                    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR);
                    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
                    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
                    glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA16F, static_cast<GLsizei>(mw), static_cast<GLsizei>(mh), 0, GL_RGBA, GL_HALF_FLOAT, nullptr);
                    gGl.bindFramebuffer(GL_FRAMEBUFFER, gPostBloomFbo[mi]);
                    gGl.framebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, gPostBloomTex[mi], 0);
                    gPostBloomW[mi] = mw;
                    gPostBloomH[mi] = mh;
                }
                mw = std::max(mw / 2u, 2u);
                mh = std::max(mh / 2u, 2u);
            }

            // Pass A: Prefilter + Karis Downsample -> Mip 0
            glDisable(GL_BLEND);
            gGl.bindFramebuffer(GL_FRAMEBUFFER, gPostBloomFbo[0]);
            glViewport(0, 0, static_cast<GLsizei>(gPostBloomW[0]), static_cast<GLsizei>(gPostBloomH[0]));
            gGl.activeTexture(GL_TEXTURE0);
            glBindTexture(GL_TEXTURE_2D, gPostSrcColorTex);
            gGl.useProgram(gPostPrefilterProg);
            gGl.uniform1i(gPostPreLocTex, 0);
            gGl.uniform2f(gPostPreLocTexel, 1.0f / static_cast<float>(vw), 1.0f / static_cast<float>(vh));
            const float thresh = std::max(gPostProcess.bloomThreshold, 0.0f);
            const float knee = std::max(thresh * std::clamp(gPostProcess.bloomSoftKnee, 0.0f, 1.0f), 1e-4f);
            gGl.uniform4f(gPostPreLocThresh, thresh, knee, 32.0f, 0.0f);
            gGl.bindVertexArray(gRtxGlVao);
            glDrawArrays(GL_TRIANGLES, 0, 3);

            // Pass B: Progressive 13-tap Downsample Mip 0 -> 1 -> 2 -> 3 -> 4
            gGl.useProgram(gPostDownProg);
            gGl.uniform1i(gPostDownLocTex, 0);
            for (int mi = 1; mi < kPostBloomMips; ++mi) {
                gGl.bindFramebuffer(GL_FRAMEBUFFER, gPostBloomFbo[mi]);
                glViewport(0, 0, static_cast<GLsizei>(gPostBloomW[mi]), static_cast<GLsizei>(gPostBloomH[mi]));
                glBindTexture(GL_TEXTURE_2D, gPostBloomTex[mi - 1]);
                gGl.uniform2f(gPostDownLocTexel, 1.0f / static_cast<float>(gPostBloomW[mi - 1]), 1.0f / static_cast<float>(gPostBloomH[mi - 1]));
                glDrawArrays(GL_TRIANGLES, 0, 3);
            }

            // Pass C: Additive 9-tap Tent Upsample Mip 4 -> 3 -> 2 -> 1 -> 0
            glEnable(GL_BLEND);
            glBlendFunc(GL_ONE, GL_ONE);
            gGl.useProgram(gPostUpProg);
            gGl.uniform1i(gPostUpLocTex, 0);
            gGl.uniform1f(gPostUpLocRadius, std::clamp(gPostProcess.bloomRadius, 0.1f, 3.5f));
            for (int mi = kPostBloomMips - 1; mi > 0; --mi) {
                gGl.bindFramebuffer(GL_FRAMEBUFFER, gPostBloomFbo[mi - 1]);
                glViewport(0, 0, static_cast<GLsizei>(gPostBloomW[mi - 1]), static_cast<GLsizei>(gPostBloomH[mi - 1]));
                glBindTexture(GL_TEXTURE_2D, gPostBloomTex[mi]);
                gGl.uniform2f(gPostUpLocTexel, 1.0f / static_cast<float>(gPostBloomW[mi]), 1.0f / static_cast<float>(gPostBloomH[mi]));
                glDrawArrays(GL_TRIANGLES, 0, 3);
            }
        }

        // Pass D: Final Unified Post-Process Composite directly back into Maya's active viewport FBO!
        glDisable(GL_BLEND);
        gGl.bindFramebuffer(GL_READ_FRAMEBUFFER, static_cast<GLuint>(prevReadFbo));
        gGl.bindFramebuffer(GL_DRAW_FRAMEBUFFER, static_cast<GLuint>(prevDrawFbo));
        glViewport(ox, oy, vw, vh);

        gGl.activeTexture(GL_TEXTURE0);
        glBindTexture(GL_TEXTURE_2D, gPostSrcColorTex);
        gGl.activeTexture(GL_TEXTURE1);
        glBindTexture(GL_TEXTURE_2D, bloomActive ? gPostBloomTex[0] : gPostSrcColorTex);
        gGl.activeTexture(GL_TEXTURE2);
        glBindTexture(GL_TEXTURE_2D, (fogActive && gPostSrcDepthTex) ? gPostSrcDepthTex : gPostSrcColorTex);

        gGl.useProgram(gPostFinalProg);
        gGl.uniform1i(gPostFinLocColor, 0);
        gGl.uniform1i(gPostFinLocBloom, 1);
        gGl.uniform1i(gPostFinLocDepth, 2);
        gGl.uniform2f(gPostFinLocTexel, 1.0f / static_cast<float>(vw), 1.0f / static_cast<float>(vh));
        // Normalize 5-mip additive energy by 0.25 so bloomIntensity=0.35..1.0 feels natural like Unreal!
        const float bloomScale = bloomActive ? (std::max(gPostProcess.bloomIntensity, 0.0f) * 0.25f) : 0.0f;
        gGl.uniform4f(
            gPostFinLocBloomParams,
            gPostProcess.bloomTint[0] * bloomScale,
            gPostProcess.bloomTint[1] * bloomScale,
            gPostProcess.bloomTint[2] * bloomScale,
            bloomActive ? 1.0f : 0.0f
        );
        const float expMul = std::pow(2.0f, std::clamp(gPostProcess.exposure, -6.0f, 6.0f));
        gGl.uniform4f(
            gPostFinLocColorParams,
            gPostProcess.colorEnabled ? 1.0f : 0.0f,
            static_cast<float>(std::clamp(gPostProcess.toneMapMode, 0, 3)),
            expMul,
            std::clamp(gPostProcess.contrast, 0.1f, 3.0f)
        );
        gGl.uniform4f(
            gPostFinLocSatTemp,
            std::clamp(gPostProcess.saturation, 0.0f, 3.0f),
            std::clamp(gPostProcess.temperature, -1.0f, 1.0f),
            std::clamp(gPostProcess.tint, -1.0f, 1.0f),
            0.0f
        );
        gGl.uniform4f(gPostFinLocLift, gPostProcess.lift[0], gPostProcess.lift[1], gPostProcess.lift[2], 0.0f);
        gGl.uniform4f(gPostFinLocGamma, gPostProcess.gamma[0], gPostProcess.gamma[1], gPostProcess.gamma[2], 0.0f);
        gGl.uniform4f(gPostFinLocGain, gPostProcess.gain[0], gPostProcess.gain[1], gPostProcess.gain[2], 0.0f);
        gGl.uniform4f(
            gPostFinLocVigParams,
            gPostProcess.vignetteEnabled ? 1.0f : 0.0f,
            std::clamp(gPostProcess.vignetteIntensity, 0.0f, 1.0f),
            std::clamp(gPostProcess.vignetteSmoothness, 0.05f, 1.0f),
            std::clamp(gPostProcess.vignetteRoundness, 0.1f, 1.0f)
        );
        gGl.uniform4f(gPostFinLocVigColor, gPostProcess.vignetteColor[0], gPostProcess.vignetteColor[1], gPostProcess.vignetteColor[2], 0.0f);
        gGl.uniform4f(
            gPostFinLocLensParams,
            std::clamp(gPostProcess.chromaticAberration, 0.0f, 2.0f),
            std::clamp(gPostProcess.sharpen, 0.0f, 2.0f),
            std::clamp(gPostProcess.grainIntensity, 0.0f, 1.0f),
            std::clamp(gPostProcess.grainSize, 0.5f, 4.0f)
        );
        const float tSeed = static_cast<float>(isPlaybackActive() ? (gFrameCounter % 1024u) : 1u);
        gGl.uniform1f(gPostFinLocTimeSeed, tSeed);
        gGl.uniform4f(
            gPostFinLocFogParams0,
            fogActive ? 1.0f : 0.0f,
            std::clamp(gPostProcess.fogDensity, 0.0f, 5.0f),
            std::max(gPostProcess.fogStart, 0.0f),
            std::clamp(gPostProcess.fogMaxOpacity, 0.0f, 1.0f)
        );
        gGl.uniform4f(
            gPostFinLocFogParams1,
            gPostProcess.fogHeight,
            std::clamp(gPostProcess.fogHeightFalloff, 0.0f, 5.0f),
            0.0f,
            0.0f
        );
        gGl.uniform4f(
            gPostFinLocFogColor,
            std::clamp(gPostProcess.fogColor[0], 0.0f, 4.0f),
            std::clamp(gPostProcess.fogColor[1], 0.0f, 4.0f),
            std::clamp(gPostProcess.fogColor[2], 0.0f, 4.0f),
            std::clamp(gPostProcess.fogAffectBackground, 0.0f, 1.0f)
        );
        if (gPostFinLocInvViewProj >= 0 && gGl.uniformMatrix4fv) {
            gGl.uniformMatrix4fv(gPostFinLocInvViewProj, 1, GL_FALSE, invVpMat);
        }
        gGl.uniform4f(gPostFinLocCamPos, camPosW[0], camPosW[1], camPosW[2], 1.0f);

        gGl.bindVertexArray(gRtxGlVao);
        glDrawArrays(GL_TRIANGLES, 0, 3);

        {
            char db[200] = {};
            snprintf(db, sizeof(db), "ok %dx%d bloom=%d(%.2f) color=%d(tm=%d) fog=%d(%.2f) vig=%d(%.2f)",
                     vw, vh, bloomActive ? 1 : 0, gPostProcess.bloomIntensity,
                     gPostProcess.colorEnabled, gPostProcess.toneMapMode,
                     fogActive ? 1 : 0, gPostProcess.fogDensity,
                     gPostProcess.vignetteEnabled, gPostProcess.vignetteIntensity);
            gPostDiagStr = db;
        }

        restoreAll();
        return MS::kSuccess;
    }
};

// Full-Viewport NVIDIA DLSS Frame Generation Pass (handles aiToon, hybrid RTX+aiToon, volumetric fog & outlines!):
// Runs AFTER all 3D shaded passes (RTX + aiToon + non-toon + fog + outlines) and BEFORE UI overlays / HUD / ImagePlanes
// so toon characters AND PBR environments are interpolated together with crisp, un-warped Maya UI/HUD!
class FullViewportFgPass : public MUserRenderOperation {
public:
    FullViewportFgPass() : MUserRenderOperation("ReaPencil_full_vp_fg") {}
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }

    MStatus execute(const MDrawContext& context) override {
        if (context.getSelectionInfo() != nullptr) return MS::kSuccess;
        if (!gUseFullViewportFgThisFrame && !(gRtxFgPresentingSubFrame && gRtxFgBurst.isFullViewport)) {
            return MS::kSuccess;
        }
        if (!gRtxEngine.isAvailable() || fullViewportFgMultiplierLimit() < 2) return MS::kSuccess;
        if (!ensureFullFgGlPipeline()) return MS::kSuccess;

        auto tFgPassStart = std::chrono::steady_clock::now();
        int ox = 0, oy = 0, vw = 0, vh = 0;
        context.getViewportDimensions(ox, oy, vw, vh);
        if (vw < 64 || vh < 64) return MS::kSuccess;
        const uint32_t uw = static_cast<uint32_t>(vw);
        const uint32_t uh = static_cast<uint32_t>(vh);
        const bool isPlaying = isPlaybackActive();
        const bool isInteractive = (gRtxForceInteractionMode >= 0)
            ? (gRtxForceInteractionMode != 0)
            : (MGlobal::mayaState() == MGlobal::kInteractive);

        // Save OpenGL state cleanly
        GLint prevProg = 0, prevVao = 0, prevActiveTex = 0, prevTex0 = 0, prevTex1 = 0;
        GLint prevPackAlign = 4, prevUnpackAlign = 4;
        GLint prevReadFbo = 0, prevDrawFbo = 0;
        GLint prevViewport[4] = { ox, oy, vw, vh };
        GLboolean prevBlend = glIsEnabled(GL_BLEND);
        GLboolean prevDepth = glIsEnabled(GL_DEPTH_TEST);
        GLboolean prevCull = glIsEnabled(GL_CULL_FACE);
        GLboolean prevScissor = glIsEnabled(GL_SCISSOR_TEST);
        GLboolean prevSrgb = glIsEnabled(GL_FRAMEBUFFER_SRGB);
        GLboolean prevDepthMask = GL_TRUE;
        GLboolean prevColorMask[4] = { GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE };
        GLint prevDepthFunc = GL_LESS;
        glGetIntegerv(GL_CURRENT_PROGRAM, &prevProg);
        glGetIntegerv(GL_VERTEX_ARRAY_BINDING, &prevVao);
        glGetIntegerv(GL_ACTIVE_TEXTURE, &prevActiveTex);
        glGetIntegerv(GL_PACK_ALIGNMENT, &prevPackAlign);
        glGetIntegerv(GL_UNPACK_ALIGNMENT, &prevUnpackAlign);
        glGetIntegerv(GL_VIEWPORT, prevViewport);
        glGetBooleanv(GL_DEPTH_WRITEMASK, &prevDepthMask);
        glGetBooleanv(GL_COLOR_WRITEMASK, prevColorMask);
        glGetIntegerv(GL_DEPTH_FUNC, &prevDepthFunc);
        if (gGl.bindFramebuffer) {
            glGetIntegerv(GL_READ_FRAMEBUFFER_BINDING, &prevReadFbo);
            glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &prevDrawFbo);
        }

        auto drawFullQuadTex = [&](GLuint colTex, GLuint depTex, bool writeDepth) {
            const bool doDepth = writeDepth && (depTex != 0u);
            GLint prevSamp0 = 0, prevSamp1 = 0;
            constexpr GLenum kGlSamplerBinding = 0x8919;
            gGl.activeTexture(GL_TEXTURE0);
            glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex0);
            if (gGl.bindSampler) {
                glGetIntegerv(kGlSamplerBinding, &prevSamp0);
                gGl.bindSampler(0, 0);
            }
            glBindTexture(GL_TEXTURE_2D, colTex);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);

            gGl.activeTexture(GL_TEXTURE1);
            glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex1);
            if (gGl.bindSampler) {
                glGetIntegerv(kGlSamplerBinding, &prevSamp1);
                gGl.bindSampler(1, 0);
            }
            if (doDepth) {
                glBindTexture(GL_TEXTURE_2D, depTex);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
            }

            if (prevScissor) glDisable(GL_SCISSOR_TEST);
            if (prevSrgb) glDisable(GL_FRAMEBUFFER_SRGB);
            glViewport(ox, oy, vw, vh);
            glDisable(GL_BLEND);
            glDisable(GL_CULL_FACE);
            glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);
            if (doDepth) {
                glEnable(GL_DEPTH_TEST);
                glDepthFunc(GL_ALWAYS);
                glDepthMask(GL_TRUE);
            } else {
                glDisable(GL_DEPTH_TEST);
                glDepthMask(GL_FALSE);
            }

            gGl.useProgram(gFullFgProg);
            gGl.uniform1i(gFullFgLocColor, 0);
            gGl.uniform1i(gFullFgLocDepth, 1);
            gGl.uniform1f(gFullFgLocWriteDepth, doDepth ? 1.0f : 0.0f);
            gGl.bindVertexArray(gRtxGlVao);
            glDrawArrays(GL_TRIANGLES, 0, 3);

            gGl.bindVertexArray(static_cast<GLuint>(prevVao));
            gGl.useProgram(static_cast<GLuint>(prevProg));
            gGl.activeTexture(GL_TEXTURE1);
            glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex1));
            if (gGl.bindSampler) gGl.bindSampler(1, static_cast<GLuint>(prevSamp1));
            gGl.activeTexture(GL_TEXTURE0);
            glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex0));
            if (gGl.bindSampler) gGl.bindSampler(0, static_cast<GLuint>(prevSamp0));
            gGl.activeTexture(static_cast<GLenum>(prevActiveTex));
        };

        auto drawFullQuad = [&](const uint16_t* colPtr, uint32_t cw, uint32_t ch, const float* depPtr, uint32_t dw, uint32_t dh, bool writeDepth) {
            glPixelStorei(GL_UNPACK_ALIGNMENT, 1);
            if (!gFullFgColorTex) glGenTextures(1, &gFullFgColorTex);
            gGl.activeTexture(GL_TEXTURE0);
            glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex0);
            glBindTexture(GL_TEXTURE_2D, gFullFgColorTex);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
            if (gFullFgColorW != cw || gFullFgColorH != ch) {
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
                glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA16F, static_cast<GLsizei>(cw), static_cast<GLsizei>(ch), 0, GL_RGBA, GL_HALF_FLOAT, colPtr);
                gFullFgColorW = cw;
                gFullFgColorH = ch;
            } else {
                glTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, static_cast<GLsizei>(cw), static_cast<GLsizei>(ch), GL_RGBA, GL_HALF_FLOAT, colPtr);
            }
            glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex0));

            const bool doDepth = writeDepth && depPtr && dw > 0u && dh > 0u;
            if (doDepth) {
                if (!gFullFgDepthTex) glGenTextures(1, &gFullFgDepthTex);
                gGl.activeTexture(GL_TEXTURE1);
                glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex1);
                glBindTexture(GL_TEXTURE_2D, gFullFgDepthTex);
                if (gFullFgDepthW != dw || gFullFgDepthH != dh) {
                    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
                    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
                    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
                    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
                    glTexImage2D(GL_TEXTURE_2D, 0, GL_R32F, static_cast<GLsizei>(dw), static_cast<GLsizei>(dh), 0, GL_RED, GL_FLOAT, depPtr);
                    gFullFgDepthW = dw;
                    gFullFgDepthH = dh;
                } else {
                    glTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, static_cast<GLsizei>(dw), static_cast<GLsizei>(dh), GL_RED, GL_FLOAT, depPtr);
                }
                glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex1));
            }
            gGl.activeTexture(static_cast<GLenum>(prevActiveTex));
            drawFullQuadTex(gFullFgColorTex, doDepth ? gFullFgDepthTex : 0u, doDepth);
        };

        auto restoreGl = [&]() {
            if (gGl.bindFramebuffer) {
                gGl.bindFramebuffer(GL_READ_FRAMEBUFFER, static_cast<GLuint>(prevReadFbo));
                gGl.bindFramebuffer(GL_DRAW_FRAMEBUFFER, static_cast<GLuint>(prevDrawFbo));
            }
            glViewport(prevViewport[0], prevViewport[1], prevViewport[2], prevViewport[3]);
            glPixelStorei(GL_PACK_ALIGNMENT, prevPackAlign);
            glPixelStorei(GL_UNPACK_ALIGNMENT, prevUnpackAlign);
            if (prevSrgb) glEnable(GL_FRAMEBUFFER_SRGB); else glDisable(GL_FRAMEBUFFER_SRGB);
            if (prevScissor) glEnable(GL_SCISSOR_TEST); else glDisable(GL_SCISSOR_TEST);
            if (prevBlend) glEnable(GL_BLEND); else glDisable(GL_BLEND);
            if (prevDepth) glEnable(GL_DEPTH_TEST); else glDisable(GL_DEPTH_TEST);
            if (prevCull) glEnable(GL_CULL_FACE); else glDisable(GL_CULL_FACE);
            glDepthFunc(static_cast<GLenum>(prevDepthFunc));
            glDepthMask(prevDepthMask);
            glColorMask(prevColorMask[0], prevColorMask[1], prevColorMask[2], prevColorMask[3]);
            gFrameProf.fullFgMs = std::chrono::duration<double, std::milli>(
                std::chrono::steady_clock::now() - tFgPassStart
            ).count();
        };

        // Fast paced sub-frame presentation (~0.15ms Zero-Copy GPU!): pop G2..GK or Real N and draw color + depth!
        if (gRtxFgPresentingSubFrame && gRtxFgBurst.isFullViewport) {
            gRtxFgPresentingSubFrame = false;
            if (isPlaying && gRtxFgBurst.hasPending() &&
                gRtxFgBurst.displayW == uw && gRtxFgBurst.displayH == uh) {
                RtxFgBurstFrame curF = std::move(gRtxFgBurst.frames[gRtxFgBurst.nextIndex++]);
                if (curF.glTex != 0u && curF.w == uw && curF.h == uh) {
                    drawFullQuadTex(curF.glTex, gRtxFgBurst.zcDepthTex, gRtxFgBurst.zcDepthTex != 0u);
                    if (!gRtxFgBurst.hasPending()) {
                        gGlInterop.flushFgHoldSignal();
                    }
                } else if (!curF.rgba16f.empty() && curF.w == uw && curF.h == uh) {
                    const float* depPtr = (gRtxFgBurst.depth32f.size() == static_cast<size_t>(uw) * uh)
                        ? gRtxFgBurst.depth32f.data()
                        : nullptr;
                    drawFullQuad(curF.rgba16f.data(), curF.w, curF.h, depPtr, uw, uh, depPtr != nullptr);
                }
                restoreGl();
                return MS::kSuccess;
            }
            if (gRtxFgBurst.hasPending()) {
                gGlInterop.flushFgHoldSignal();
                gRtxFgBurst.clear();
            }
            restoreGl();
            return MS::kSuccess;
        }

        // Real playback frame: capture composited viewport color+depth, run DLSS-G, display G1 now & queue [G2..GK, Real]!
        if (!isPlaying || !isInteractive || gRtxDlssFgMode == 0u) {
            restoreGl();
            return MS::kSuccess;
        }

        const bool enteredPlayback = isPlaying && !gRtxPrevFramePlaying;
        const double curTimelineVal = MAnimControl::currentTime().value();
        auto tNow = std::chrono::steady_clock::now();
        const bool fgDiscontinuity = computePlaybackFgDiscontinuity(curTimelineVal, enteredPlayback, tNow);

        const int fgMaxMult = fullViewportFgMultiplierLimit();
        const uint32_t fgMult = (fgMaxMult >= 2)
            ? resolveDlssFgMultiplier(gRtxDlssFgMode, fgMaxMult, gRtxPlaybackEmaIntervalMs, getPrimaryDisplayHz(), gRtxPlaybackRealRenderMs)
            : 1u;
        gRtxDlssFgActiveMult = fgMult;
        if (fgMult < 2u) {
            restoreGl();
            return MS::kSuccess;
        }

        MStatus st;
        MMatrix viewProj = context.getMatrix(MFrameContext::kViewProjMtx, &st);
        if (!st) { restoreGl(); return MS::kSuccess; }
        MMatrix invViewProj = viewProj.inverse();
        MStatus stView, stProj;
        MMatrix viewMtx = context.getMatrix(MFrameContext::kViewMtx, &stView);
        MMatrix projMtx = context.getMatrix(MFrameContext::kProjectionMtx, &stProj);

        reatoon_rtx::RtxFrameParams fp = {};
        for (int r = 0; r < 4; ++r) {
            for (int c = 0; c < 4; ++c) {
                fp.viewProj[r * 4 + c] = static_cast<float>(viewProj(r, c));
                fp.invViewProj[r * 4 + c] = static_cast<float>(invViewProj(r, c));
            }
        }
        if (stView && stProj) {
            for (int r = 0; r < 4; ++r) {
                for (int c = 0; c < 4; ++c) {
                    fp.viewMatrix[r * 4 + c] = static_cast<float>(viewMtx(r, c));
                }
                fp.projMatrix[r * 4 + 0] = static_cast<float>(projMtx(r, 0));
                fp.projMatrix[r * 4 + 1] = static_cast<float>(-projMtx(r, 1));
                fp.projMatrix[r * 4 + 2] = static_cast<float>(0.5 * projMtx(r, 2) + 0.5 * projMtx(r, 3));
                fp.projMatrix[r * 4 + 3] = static_cast<float>(projMtx(r, 3));
            }
            fp.hasViewProjMatrices = true;
        }
        fp.camPos[0] = gMainEyeVector[0];
        fp.camPos[1] = gMainEyeVector[1];
        fp.camPos[2] = gMainEyeVector[2];
        if (gRtxCamBasisValid) {
            std::memcpy(fp.camRight, gRtxCamRight, sizeof(fp.camRight));
            std::memcpy(fp.camUp, gRtxCamUp, sizeof(fp.camUp));
            std::memcpy(fp.camFwd, gRtxCamFwd, sizeof(fp.camFwd));
            fp.camNear = gRtxCamNear;
            fp.camFar = gRtxCamFar;
            fp.camFovY = gRtxCamFovY;
            fp.camIsOrtho = gRtxCamIsOrtho;
        }
        fp.dlssFgMultiplier = fgMult;
        fp.dlssFgReset = fgDiscontinuity;
        fp.upscaler = gRtxUpscaler;
        fp.cameraViewId = gCameraViewId;
        fp.fgFrameTimeMs = static_cast<float>(gRtxPlaybackEmaIntervalMs);
        fp.fgUseSceneMotion = gRtxActiveThisFrame && gRtxHandlesAiToon && !gRtxLastFrameReprojected;

        // GPU-only resolve/copy of Maya viewport color (RGBA16F) & depth into single-sampled gFullFgResolveFbo
        // (works identically for both MSAA 8x and non-MSAA FBOs, with zero CPU stalls!).
        auto tFg0 = std::chrono::steady_clock::now();
        GLint sampleBufs = 0;
        glGetIntegerv(GL_SAMPLE_BUFFERS, &sampleBufs);
        GLint srcDepthFmt = GL_DEPTH24_STENCIL8;
        GLenum blitColErr = GL_NO_ERROR;
        GLenum blitDepErr = GL_NO_ERROR;
        bool resolveReady = false;
        const bool canFboBlit = (gGl.genFramebuffers && gGl.bindFramebuffer && gGl.framebufferTexture2D && gGl.blitFramebuffer);
        const bool wantZeroCopyFg = gRtxUpscaler == 0u && canFboBlit && !gFullFgZcDisabled && gFullFgCopyProg != 0u &&
                                    gGl.drawBuffers != nullptr && gGl.checkFramebufferStatus != nullptr &&
                                    gGlInterop.isAvailable();

        auto ensureResolveFbo = [&](GLint depthFmt) {
            if (!gFullFgResolveFbo) gGl.genFramebuffers(1, &gFullFgResolveFbo);
            if (!gFullFgResolveColorTex) glGenTextures(1, &gFullFgResolveColorTex);
            if (!gFullFgResolveDepthTex) glGenTextures(1, &gFullFgResolveDepthTex);
            if (gFullFgResolveW == uw && gFullFgResolveH == uh && gFullFgResolveDepthFmt == depthFmt) return;
            gGl.activeTexture(GL_TEXTURE0);
            glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex0);
            glBindTexture(GL_TEXTURE_2D, gFullFgResolveColorTex);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
            glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA16F, vw, vh, 0, GL_RGBA, GL_HALF_FLOAT, nullptr);
            glBindTexture(GL_TEXTURE_2D, gFullFgResolveDepthTex);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
            glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
            GLenum depthAttach = GL_DEPTH_ATTACHMENT;
            if (depthFmt == GL_DEPTH24_STENCIL8) {
                glTexImage2D(GL_TEXTURE_2D, 0, GL_DEPTH24_STENCIL8, vw, vh, 0, GL_DEPTH_STENCIL, GL_UNSIGNED_INT_24_8, nullptr);
                depthAttach = GL_DEPTH_STENCIL_ATTACHMENT;
            } else if (depthFmt == GL_DEPTH32F_STENCIL8) {
                glTexImage2D(GL_TEXTURE_2D, 0, GL_DEPTH32F_STENCIL8, vw, vh, 0, GL_DEPTH_STENCIL, GL_FLOAT_32_UNSIGNED_INT_24_8_REV, nullptr);
                depthAttach = GL_DEPTH_STENCIL_ATTACHMENT;
            } else {
                glTexImage2D(GL_TEXTURE_2D, 0, depthFmt, vw, vh, 0, GL_DEPTH_COMPONENT, GL_FLOAT, nullptr);
                depthAttach = GL_DEPTH_ATTACHMENT;
            }
            glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex0));
            gGl.activeTexture(static_cast<GLenum>(prevActiveTex));

            gGl.bindFramebuffer(GL_FRAMEBUFFER, gFullFgResolveFbo);
            gGl.framebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, gFullFgResolveColorTex, 0);
            gGl.framebufferTexture2D(GL_FRAMEBUFFER, GL_DEPTH_STENCIL_ATTACHMENT, GL_TEXTURE_2D, 0, 0);
            gGl.framebufferTexture2D(GL_FRAMEBUFFER, depthAttach, GL_TEXTURE_2D, gFullFgResolveDepthTex, 0);
            gFullFgResolveW = uw;
            gFullFgResolveH = uh;
            gFullFgResolveDepthFmt = depthFmt;
        };

        if (canFboBlit && (wantZeroCopyFg || sampleBufs > 0)) {
            if (prevReadFbo != 0 && gGl.getFramebufferAttachmentParameteriv) {
                while (glGetError() != GL_NO_ERROR) {}
                GLint objType = 0, objName = 0;
                gGl.getFramebufferAttachmentParameteriv(GL_READ_FRAMEBUFFER, GL_DEPTH_ATTACHMENT, GL_FRAMEBUFFER_ATTACHMENT_OBJECT_TYPE, &objType);
                gGl.getFramebufferAttachmentParameteriv(GL_READ_FRAMEBUFFER, GL_DEPTH_ATTACHMENT, GL_FRAMEBUFFER_ATTACHMENT_OBJECT_NAME, &objName);
                if (objType == GL_RENDERBUFFER && objName != 0 && gGl.bindRenderbuffer && gGl.getRenderbufferParameteriv) {
                    GLint prevRbo = 0;
                    glGetIntegerv(GL_RENDERBUFFER_BINDING, &prevRbo);
                    gGl.bindRenderbuffer(GL_RENDERBUFFER, static_cast<GLuint>(objName));
                    GLint qFmt = 0;
                    gGl.getRenderbufferParameteriv(GL_RENDERBUFFER, GL_RENDERBUFFER_INTERNAL_FORMAT, &qFmt);
                    gGl.bindRenderbuffer(GL_RENDERBUFFER, static_cast<GLuint>(prevRbo));
                    if (qFmt != 0) srcDepthFmt = qFmt;
                } else if (objType == GL_TEXTURE && objName != 0) {
                    GLint qFmt = 0;
                    if (sampleBufs > 0) {
                        GLint prevTexMs = 0;
                        glGetIntegerv(GL_TEXTURE_BINDING_2D_MULTISAMPLE, &prevTexMs);
                        glBindTexture(GL_TEXTURE_2D_MULTISAMPLE, static_cast<GLuint>(objName));
                        glGetTexLevelParameteriv(GL_TEXTURE_2D_MULTISAMPLE, 0, GL_TEXTURE_INTERNAL_FORMAT, &qFmt);
                        glBindTexture(GL_TEXTURE_2D_MULTISAMPLE, static_cast<GLuint>(prevTexMs));
                    } else {
                        gGl.activeTexture(GL_TEXTURE0);
                        glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex0);
                        glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(objName));
                        glGetTexLevelParameteriv(GL_TEXTURE_2D, 0, GL_TEXTURE_INTERNAL_FORMAT, &qFmt);
                        glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex0));
                        gGl.activeTexture(static_cast<GLenum>(prevActiveTex));
                    }
                    if (qFmt != 0) srcDepthFmt = qFmt;
                }
                while (glGetError() != GL_NO_ERROR) {}
            }

            ensureResolveFbo(srcDepthFmt);
            if (prevScissor) glDisable(GL_SCISSOR_TEST);
            if (prevSrgb) glDisable(GL_FRAMEBUFFER_SRGB);
            glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);
            glDepthMask(GL_TRUE);

            while (glGetError() != GL_NO_ERROR) {}
            gGl.bindFramebuffer(GL_READ_FRAMEBUFFER, static_cast<GLuint>(prevReadFbo));
            gGl.bindFramebuffer(GL_DRAW_FRAMEBUFFER, gFullFgResolveFbo);
            gGl.blitFramebuffer(ox, oy, ox + vw, oy + vh, 0, 0, vw, vh, GL_COLOR_BUFFER_BIT, GL_NEAREST);
            blitColErr = glGetError();
            gGl.blitFramebuffer(ox, oy, ox + vw, oy + vh, 0, 0, vw, vh, GL_DEPTH_BUFFER_BIT, GL_NEAREST);
            blitDepErr = glGetError();
            if (blitDepErr != GL_NO_ERROR && srcDepthFmt != GL_DEPTH_COMPONENT32F) {
                ensureResolveFbo(GL_DEPTH_COMPONENT32F);
                gGl.bindFramebuffer(GL_READ_FRAMEBUFFER, static_cast<GLuint>(prevReadFbo));
                gGl.bindFramebuffer(GL_DRAW_FRAMEBUFFER, gFullFgResolveFbo);
                gGl.blitFramebuffer(ox, oy, ox + vw, oy + vh, 0, 0, vw, vh, GL_DEPTH_BUFFER_BIT, GL_NEAREST);
                blitDepErr = glGetError();
            }
            resolveReady = (blitColErr == GL_NO_ERROR);
            gGl.bindFramebuffer(GL_READ_FRAMEBUFFER, static_cast<GLuint>(prevReadFbo));
            gGl.bindFramebuffer(GL_DRAW_FRAMEBUFFER, static_cast<GLuint>(prevDrawFbo));
        }

        // Fast Path: 100% Zero-Copy GPU Full-Viewport DLSS-FG (ZERO glReadPixels, ZERO CPU memcpy, ZERO waitGpu stalls!)
        if (wantZeroCopyFg && resolveReady) {
            gGlInterop.flushPendingSignal();
            gGlInterop.flushFgHoldSignal();
            reatoon_rtx::RtxFgExtInteropTargets extTargets = {};
            if (gRtxEngine.prepareExternalFrameGenInterop(uw, uh, extTargets) && extTargets.valid) {
                bool fgImpFail = false;
                GLuint zcExtCol = gGlInterop.importSlotInternal(gGlInterop.fgExtColorSlot, extTargets.extColor, GL_RGBA16F, fgImpFail);
                GLuint zcExtDep = gGlInterop.importSlotInternal(gGlInterop.fgExtDepthSlot, extTargets.extDepth, GL_R32F, fgImpFail);
                GLuint zcSem = gGlInterop.importOrGetSem(extTargets.fenceNtHandle, extTargets.fenceGen);
                GLuint zcGen[reatoon_rtx::kRtxFgMaxGenFrames] = {};
                const uint32_t nGenSlots = std::min(extTargets.genOutCount, reatoon_rtx::kRtxFgMaxGenFrames);
                bool allGenImported = (nGenSlots > 0u);
                for (uint32_t gi = 0u; gi < nGenSlots; ++gi) {
                    zcGen[gi] = gGlInterop.importSlotInternal(gGlInterop.fgGenSlots[gi], extTargets.genOut[gi], GL_RGBA16F, fgImpFail);
                    if (zcGen[gi] == 0u) {
                        allGenImported = false;
                        break;
                    }
                }
                if (!fgImpFail && zcExtCol != 0u && zcExtDep != 0u && zcSem != 0u && allGenImported) {
                    if (!gFullFgZcFbo) gGl.genFramebuffers(1, &gFullFgZcFbo);
                    gGl.bindFramebuffer(GL_FRAMEBUFFER, gFullFgZcFbo);
                    if (gFullFgZcFboColTex != zcExtCol || gFullFgZcFboDepTex != zcExtDep ||
                        gFullFgZcFboColGen != extTargets.extColor.generation ||
                        gFullFgZcFboDepGen != extTargets.extDepth.generation) {
                        gGl.framebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, zcExtCol, 0);
                        gGl.framebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT1, GL_TEXTURE_2D, zcExtDep, 0);
                        const GLenum drawBufs[2] = { GL_COLOR_ATTACHMENT0, GL_COLOR_ATTACHMENT1 };
                        gGl.drawBuffers(2, drawBufs);
                        gFullFgZcFboColTex = zcExtCol;
                        gFullFgZcFboDepTex = zcExtDep;
                        gFullFgZcFboColGen = extTargets.extColor.generation;
                        gFullFgZcFboDepGen = extTargets.extDepth.generation;
                    }
                    if (gGl.checkFramebufferStatus(GL_FRAMEBUFFER) == GL_FRAMEBUFFER_COMPLETE) {
                        // Ensure previous DX12 FG pass finished reading zcExtCol/zcExtDep before GL overwrites them
                        if (gGlInterop.fgLastDxDoneVal != 0ull) {
                            const GLuint prevExtTexs[2] = { zcExtCol, zcExtDep };
                            gGlInterop.waitDx12(gGlInterop.fgLastDxDoneVal, prevExtTexs, 2u);
                        }

                        GLint prevCopySamp0 = 0, prevCopySamp1 = 0;
                        constexpr GLenum kGlSamplerBinding = 0x8919;
                        gGl.activeTexture(GL_TEXTURE0);
                        glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex0);
                        if (gGl.bindSampler) {
                            glGetIntegerv(kGlSamplerBinding, &prevCopySamp0);
                            gGl.bindSampler(0, 0);
                        }
                        glBindTexture(GL_TEXTURE_2D, gFullFgResolveColorTex);
                        gGl.activeTexture(GL_TEXTURE1);
                        glGetIntegerv(GL_TEXTURE_BINDING_2D, &prevTex1);
                        if (gGl.bindSampler) {
                            glGetIntegerv(kGlSamplerBinding, &prevCopySamp1);
                            gGl.bindSampler(1, 0);
                        }
                        glBindTexture(GL_TEXTURE_2D, gFullFgResolveDepthTex);

                        if (prevScissor) glDisable(GL_SCISSOR_TEST);
                        if (prevSrgb) glDisable(GL_FRAMEBUFFER_SRGB);
                        glViewport(0, 0, vw, vh);
                        glDisable(GL_BLEND);
                        glDisable(GL_DEPTH_TEST);
                        glDisable(GL_CULL_FACE);
                        glDepthMask(GL_FALSE);
                        glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);

                        gGl.useProgram(gFullFgCopyProg);
                        gGl.uniform1i(gFullFgCopyLocColor, 0);
                        gGl.uniform1i(gFullFgCopyLocDepth, 1);
                        gGl.uniform1f(gFullFgCopyLocHasDepth, (blitDepErr == GL_NO_ERROR) ? 1.0f : 0.0f);
                        gGl.bindVertexArray(gRtxGlVao);
                        glDrawArrays(GL_TRIANGLES, 0, 3);

                        gGl.bindVertexArray(static_cast<GLuint>(prevVao));
                        gGl.useProgram(static_cast<GLuint>(prevProg));
                        gGl.activeTexture(GL_TEXTURE1);
                        glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex1));
                        if (gGl.bindSampler) gGl.bindSampler(1, static_cast<GLuint>(prevCopySamp1));
                        gGl.activeTexture(GL_TEXTURE0);
                        glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(prevTex0));
                        if (gGl.bindSampler) gGl.bindSampler(0, static_cast<GLuint>(prevCopySamp0));
                        gGl.activeTexture(static_cast<GLenum>(prevActiveTex));
                        gGl.bindFramebuffer(GL_READ_FRAMEBUFFER, static_cast<GLuint>(prevReadFbo));
                        gGl.bindFramebuffer(GL_DRAW_FRAMEBUFFER, static_cast<GLuint>(prevDrawFbo));

                        const GLuint extSyncTexs[2] = { zcExtCol, zcExtDep };
                        const uint64_t glReadyVal = gRtxEngine.reserveInteropFenceValue();
                        gGlInterop.signalGlDone(glReadyVal, extSyncTexs, 2u);

                        uint64_t dxDoneVal = 0ull;
                        uint32_t genCount = 0u;
                        gRtxAsync.waitIdle();
                        bool zcOk = gRtxEngine.evaluateExternalFrameGenZeroCopy(
                            uw, uh, fp, fgDiscontinuity, glReadyVal, dxDoneVal, genCount);
                        if (zcOk) {
                            gGlInterop.fgLastDxDoneVal = dxDoneVal;
                            if (genCount > 0u && genCount <= nGenSlots) {
                                GLuint waitTexs[GlRtxInteropState::kMaxSyncTexs] = {};
                                GLuint waitNum = 0u;
                                waitTexs[waitNum++] = zcExtCol;
                                waitTexs[waitNum++] = zcExtDep;
                                for (uint32_t gi = 0u; gi < genCount && waitNum < GlRtxInteropState::kMaxSyncTexs; ++gi) {
                                    waitTexs[waitNum++] = zcGen[gi];
                                }
                                gGlInterop.waitDx12(dxDoneVal, waitTexs, waitNum);
                                gGlInterop.setFgHold(waitTexs, waitNum);

                                gRtxFgBurst.clear();
                                gRtxFgBurst.frames.reserve(genCount);
                                for (uint32_t gi = 1u; gi < genCount; ++gi) {
                                    RtxFgBurstFrame bf;
                                    bf.glTex = zcGen[gi];
                                    bf.w = uw;
                                    bf.h = uh;
                                    bf.isReal = false;
                                    gRtxFgBurst.frames.push_back(std::move(bf));
                                }
                                {
                                    RtxFgBurstFrame realF;
                                    realF.glTex = zcExtCol;
                                    realF.w = uw;
                                    realF.h = uh;
                                    realF.isReal = true;
                                    gRtxFgBurst.frames.push_back(std::move(realF));
                                }
                                gRtxFgBurst.nextIndex = 0;
                                gRtxFgBurst.timelineTime = curTimelineVal;
                                if (gRtxSetupCamWorldValid) {
                                    std::memcpy(gRtxFgBurst.camWorld, gRtxSetupCamWorld, sizeof(gRtxFgBurst.camWorld));
                                    gRtxFgBurst.camWorldValid = true;
                                } else {
                                    gRtxFgBurst.camWorldValid = false;
                                }
                                gRtxFgBurst.displayW = uw;
                                gRtxFgBurst.displayH = uh;
                                gRtxFgBurst.sceneGen = gSetupSceneGenThisFrame;
                                gRtxFgBurst.isFullViewport = true;
                                gRtxFgBurst.rtxOwnsAll = gRtxActiveThisFrame;
                                gRtxFgBurst.zeroCopy = true;
                                gRtxFgBurst.zcDepthTex = zcExtDep;
                                gRtxFgBurst.panelName = gSetupPanelNameThisFrame;
                                gRtxFgBurst.hasNextPresentTime = false;
                                gRtxFgGeneratedTotal += genCount;
                                computeFgBurstPacing(genCount, gRtxFgBurst.frames.size(), gFrameProf.frameStart);

                                // Display interpolated G1 right now directly from GPU shared texture!
                                drawFullQuadTex(zcGen[0], 0u, false);
                                restoreGl();
                                int nextMs = static_cast<int>(std::clamp(std::round(gRtxFgBurst.subIntervalMs), 0.0, 45.0));
                                char pyBuf[128] = {};
                                snprintf(pyBuf, sizeof(pyBuf), "import reatoon.toon_viewport as _tv; _tv._schedule_rtx_fg_present(%d)", nextMs);
                                MGlobal::executePythonCommandOnIdle(pyBuf, false);
                                return MS::kSuccess;
                            }
                            restoreGl();
                            return MS::kSuccess;
                        }
                    } else {
                        gFullFgZcDisabled = true;
                        gGl.bindFramebuffer(GL_READ_FRAMEBUFFER, static_cast<GLuint>(prevReadFbo));
                        gGl.bindFramebuffer(GL_DRAW_FRAMEBUFFER, static_cast<GLuint>(prevDrawFbo));
                    }
                } else if (fgImpFail) {
                    gFullFgZcDisabled = true;
                }
            }
        }

        // The FSR path stages the composited color and depth. Invalid captures
        // leave Maya's original frame in place and reset temporal history.
        if (gRtxUpscaler == 1u && sampleBufs > 0 && (!resolveReady || blitDepErr != GL_NO_ERROR)) {
            gRtxEngine.resetFrameGen();
            restoreGl();
            return MS::kSuccess;
        }
        if (gRtxUpscaler == 1u) while (glGetError() != GL_NO_ERROR) {}

        gFullFgReadColor.resize(static_cast<size_t>(uw) * uh * 4u);
        gFullFgReadDepth.resize(static_cast<size_t>(uw) * uh);
        glPixelStorei(GL_PACK_ALIGNMENT, 1);
        auto tFgColEnd = tFg0;
        if (resolveReady) {
            gGl.bindFramebuffer(GL_READ_FRAMEBUFFER, gFullFgResolveFbo);
            gGl.bindFramebuffer(GL_DRAW_FRAMEBUFFER, static_cast<GLuint>(prevDrawFbo));
            glReadPixels(0, 0, vw, vh, GL_RGBA, GL_HALF_FLOAT, gFullFgReadColor.data());
            tFgColEnd = std::chrono::steady_clock::now();
            if (blitDepErr == GL_NO_ERROR) {
                glReadPixels(0, 0, vw, vh, GL_DEPTH_COMPONENT, GL_FLOAT, gFullFgReadDepth.data());
            } else {
                std::fill(gFullFgReadDepth.begin(), gFullFgReadDepth.end(), 1.0f);
            }
            gGl.bindFramebuffer(GL_READ_FRAMEBUFFER, static_cast<GLuint>(prevReadFbo));
        } else {
            if (sampleBufs > 0 && blitColErr != GL_NO_ERROR) {
                restoreGl();
                return MS::kSuccess;
            }
            glReadPixels(ox, oy, vw, vh, GL_RGBA, GL_HALF_FLOAT, gFullFgReadColor.data());
            tFgColEnd = std::chrono::steady_clock::now();
            glReadPixels(ox, oy, vw, vh, GL_DEPTH_COMPONENT, GL_FLOAT, gFullFgReadDepth.data());
        }
        auto tFgDepEnd = std::chrono::steady_clock::now();

        if (gRtxUpscaler == 1u && glGetError() != GL_NO_ERROR) {
            gRtxEngine.resetFrameGen();
            restoreGl();
            return MS::kSuccess;
        }
        // Interpolate the shaded image before Maya composites its UI and HUD.
        gRtxAsync.waitIdle();
        bool extOk = gRtxEngine.evaluateExternalFrameGen(gFullFgReadColor.data(), gFullFgReadDepth.data(), uw, uh, fp, fgDiscontinuity);
        auto tFgNgxEnd = std::chrono::steady_clock::now();
        if (extOk) {
            const uint32_t genCount = gRtxEngine.generatedFrameCount();
            if (genCount > 0u) {
                uint32_t g0W = 0u, g0H = 0u;
                const uint16_t* g0Ptr = gRtxEngine.getGeneratedFrame(0u, g0W, g0H);
                if (g0Ptr && g0W == uw && g0H == uh) {
                    gRtxFgBurst.clear();
                    gRtxFgBurst.frames.reserve(genCount);
                    for (uint32_t gi = 1u; gi < genCount; ++gi) {
                        uint32_t gw = 0u, gh = 0u;
                        const uint16_t* gp = gRtxEngine.getGeneratedFrame(gi, gw, gh);
                        if (gp && gw == uw && gh == uh) {
                            RtxFgBurstFrame bf;
                            bf.w = gw;
                            bf.h = gh;
                            bf.isReal = false;
                            bf.rgba16f.assign(gp, gp + static_cast<size_t>(gw) * gh * 4u);
                            gRtxFgBurst.frames.push_back(std::move(bf));
                        }
                    }
                    {
                        RtxFgBurstFrame realF;
                        realF.w = uw;
                        realF.h = uh;
                        realF.isReal = true;
                        realF.rgba16f.swap(gFullFgReadColor);
                        gRtxFgBurst.frames.push_back(std::move(realF));
                    }
                    gRtxFgBurst.depth32f.swap(gFullFgReadDepth);
                    gRtxFgBurst.nextIndex = 0;
                    gRtxFgBurst.timelineTime = curTimelineVal;
                    if (gRtxSetupCamWorldValid) {
                        std::memcpy(gRtxFgBurst.camWorld, gRtxSetupCamWorld, sizeof(gRtxFgBurst.camWorld));
                        gRtxFgBurst.camWorldValid = true;
                    } else {
                        gRtxFgBurst.camWorldValid = false;
                    }
                    gRtxFgBurst.displayW = uw;
                    gRtxFgBurst.displayH = uh;
                    gRtxFgBurst.sceneGen = gSetupSceneGenThisFrame;
                    gRtxFgBurst.isFullViewport = true;
                    gRtxFgBurst.rtxOwnsAll = gRtxActiveThisFrame;
                    gRtxFgBurst.panelName = gSetupPanelNameThisFrame;
                    gRtxFgBurst.hasNextPresentTime = false;
                    gRtxFgGeneratedTotal += genCount;
                    computeFgBurstPacing(genCount, gRtxFgBurst.frames.size(), gFrameProf.frameStart);

                    // Display interpolated G1 right now over color buffer (keeping live FBO depth intact for UI/HUD!)
                    drawFullQuad(g0Ptr, g0W, g0H, nullptr, 0u, 0u, false);
                    if (gRtxUpscaler == 1u && glGetError() == GL_NO_ERROR) ++gFsrFgPresented;
                    auto tFgDrawEnd = std::chrono::steady_clock::now();
                    restoreGl();
                    {
                        auto ms = [](auto a, auto b) { return std::chrono::duration<double, std::milli>(b - a).count(); };
                        char fgBuf[224] = {};
                        snprintf(
                            fgBuf, sizeof(fgBuf),
                            "FULL_FG %ux%u msaa=%d dfmt=0x%X cerr=%u derr=%u readCol=%.1fms readDep=%.1fms ngx=%.1fms draw=%.1fms tot=%.1fms",
                            uw, uh, static_cast<int>(sampleBufs),
                            static_cast<unsigned>(srcDepthFmt),
                            static_cast<unsigned>(blitColErr),
                            static_cast<unsigned>(blitDepErr),
                            ms(tFg0, tFgColEnd), ms(tFgColEnd, tFgDepEnd),
                            ms(tFgDepEnd, tFgNgxEnd), ms(tFgNgxEnd, tFgDrawEnd),
                            ms(tFg0, tFgDrawEnd));
                        gRtxPerfLog = fgBuf;
                    }

                    int nextMs = static_cast<int>(std::clamp(std::round(gRtxFgBurst.subIntervalMs), 0.0, 45.0));
                    char pyBuf[128] = {};
                    snprintf(pyBuf, sizeof(pyBuf), "import reatoon.toon_viewport as _tv; _tv._schedule_rtx_fg_present(%d)", nextMs);
                    MGlobal::executePythonCommandOnIdle(pyBuf, false);
                    return MS::kSuccess;
                }
            }
        }

        restoreGl();
        return MS::kSuccess;
    }
};

// High-Contrast Selection Wireframe Pass for RTX Real-Time Viewport Animation Editing:
// Draws a dark 1px contrast halo + vivid neon-green (lead) / cyan-white (secondary) quad wireframe
// over selected meshes so selection remains unmistakable even on bright HDR sunlit surfaces.
class RtxSelectionWirePass : public MUserRenderOperation {
public:
    RtxSelectionWirePass() : MUserRenderOperation("ReaPencil_rtx_sel_wire") {}
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }
    MStatus execute(const MDrawContext& context) override {
        if (!gRtxActiveThisFrame || !gRtxSelectionHighlight) return MS::kSuccess;
        // When a modeling tool is active, PreviewToonOverride::setup() already routes selected meshes into
        // OverlayPass so Maya renders native cut/bevel/extrude wireframes once without double-drawing!
        if (gModelingToolActive) return MS::kSuccess;
        auto tWireStart = std::chrono::steady_clock::now();
        if (context.getSelectionInfo() != nullptr) return MS::kSuccess;
        unsigned int style = context.getDisplayStyle();
        bool isShaded = (style & (MFrameContext::kGouraudShaded | MFrameContext::kFlatShaded | MFrameContext::kTextured)) != 0;
        if (!isShaded) return MS::kSuccess;
        if ((style & MFrameContext::kSelectionHighlighting) == 0) return MS::kSuccess;
        if (context.objectTypeExclusions() & MFrameContext::kExcludeMeshes) return MS::kSuccess;

        MString panelDest;
        if (context.renderingDestination(panelDest) != MFrameContext::k3dViewport) {
            return MS::kSuccess;
        }

        MSelectionList activeSel;
        if (!MGlobal::getActiveSelectionList(activeSel) || activeSel.length() == 0) {
            return MS::kSuccess;
        }

        // Respect viewport Isolate Select filter if active on this panel
        bool hasIsoFilter = gFrameIsoActive;
        std::unordered_set<unsigned long long> localIsoKeys;
        const std::unordered_set<unsigned long long>* activeIsoKeys = hasIsoFilter ? &gFrameIsoKeys : nullptr;
        if (!hasIsoFilter) {
            M3dView view;
            MString resPanel;
            bool isMp = false;
            if (resolveM3dViewForDestination(panelDest, &context, view, resPanel, isMp) && view.viewIsFiltered()) {
                hasIsoFilter = true;
                MSelectionList isoList;
                view.filteredObjectList(isoList);
                buildIsoKeySet(isoList, localIsoKeys);
                activeIsoKeys = &localIsoKeys;
            }
        }

        struct SelectedMeshItem {
            MDagPath path;
            unsigned long long key = 0;
            bool isLead = false;
        };
        std::vector<SelectedMeshItem> items;
        std::unordered_map<unsigned long long, size_t> seenIdx;
        constexpr size_t kMaxSelWireMeshes = 512u;

        // Collect hilited (component-edit mode) mesh keys so we don't double-draw wireframe on top of OverlayPass
        std::unordered_set<unsigned long long> hilitedMeshKeys;
        {
            MSelectionList hiliteSel;
            if (MGlobal::getHiliteList(hiliteSel) && hiliteSel.length() > 0) {
                for (unsigned hi = 0; hi < hiliteSel.length(); ++hi) {
                    MDagPath hp;
                    if (!hiliteSel.getDagPath(hi, hp) || !hp.isValid()) continue;
                    if (hp.node().hasFn(MFn::kMesh)) {
                        hilitedMeshKeys.insert(dagPathKey(hp));
                    } else {
                        MStatus hSt;
                        MItDag itH(MItDag::kDepthFirst, MFn::kMesh, &hSt);
                        if (hSt && itH.reset(hp, MItDag::kDepthFirst, MFn::kMesh)) {
                            for (; !itH.isDone(); itH.next()) {
                                MDagPath mp;
                                if (itH.getPath(mp) && mp.isValid()) hilitedMeshKeys.insert(dagPathKey(mp));
                            }
                        }
                    }
                }
            }
        }

        const unsigned selLen = activeSel.length();
        for (unsigned i = 0; i < selLen; ++i) {
            const bool isLead = (i + 1u == selLen);
            if (!isLead && items.size() >= kMaxSelWireMeshes) continue;
            MDagPath selPath;
            MObject comp;
            if (!activeSel.getDagPath(i, selPath, comp) || !selPath.isValid()) continue;
            // In component mode (verts/edges/faces), let Maya's native OverlayPass draw exact component highlights
            if (!comp.isNull()) continue;

            auto pushMesh = [&](const MDagPath& mp) {
                if (!isLead && items.size() >= kMaxSelWireMeshes) return;
                MStatus mst;
                MFnDagNode fnDag(mp, &mst);
                if (!mst || fnDag.isIntermediateObject()) return;
                if (!isDagPathShadedVisible(mp)) return;
                if (hasIsoFilter && (!activeIsoKeys || !isPathInIsoKeys(mp, *activeIsoKeys))) return;
                unsigned long long k = dagPathKey(mp);
                if (!hilitedMeshKeys.empty() && hilitedMeshKeys.count(k) > 0) return;
                auto it = seenIdx.find(k);
                if (it != seenIdx.end()) {
                    if (isLead) items[it->second].isLead = true;
                } else {
                    seenIdx[k] = items.size();
                    items.push_back({mp, k, isLead});
                }
            };

            if (selPath.node().hasFn(MFn::kMesh)) {
                pushMesh(selPath);
            } else {
                MStatus ditSt;
                MItDag itDag(MItDag::kDepthFirst, MFn::kMesh, &ditSt);
                if (ditSt && itDag.reset(selPath, MItDag::kDepthFirst, MFn::kMesh)) {
                    for (; !itDag.isDone(); itDag.next()) {
                        if (!isLead && items.size() >= kMaxSelWireMeshes) break;
                        MDagPath mp;
                        if (itDag.getPath(mp) && mp.isValid()) {
                            pushMesh(mp);
                        }
                    }
                }
            }
        }

        if (items.empty()) return MS::kSuccess;
        if (!ensureRtxSelWirePipeline()) return MS::kSuccess;

        int ox = 0, oy = 0, vw = 0, vh = 0;
        context.getViewportDimensions(ox, oy, vw, vh);
        if (vw <= 0 || vh <= 0) return MS::kSuccess;

        MStatus st;
        MMatrix viewProj = context.getMatrix(MFrameContext::kViewProjMtx, &st);
        if (!st) return MS::kSuccess;

        // Save OpenGL state cleanly
        GLint prevProg = 0, prevVao = 0, prevVbo = 0, prevEbo = 0;
        GLint prevDepthFunc = GL_LESS;
        GLint prevSrcRgb = GL_SRC_ALPHA, prevDstRgb = GL_ONE_MINUS_SRC_ALPHA;
        GLint prevSrcAlpha = GL_SRC_ALPHA, prevDstAlpha = GL_ONE_MINUS_SRC_ALPHA;
        GLboolean prevBlend = glIsEnabled(GL_BLEND);
        GLboolean prevDepth = glIsEnabled(GL_DEPTH_TEST);
        GLboolean prevCull = glIsEnabled(GL_CULL_FACE);
        GLboolean prevDepthMask = GL_TRUE;
        glGetIntegerv(GL_CURRENT_PROGRAM, &prevProg);
        glGetIntegerv(GL_VERTEX_ARRAY_BINDING, &prevVao);
        glGetIntegerv(GL_ARRAY_BUFFER_BINDING, &prevVbo);
        glGetIntegerv(GL_ELEMENT_ARRAY_BUFFER_BINDING, &prevEbo);
        glGetIntegerv(GL_DEPTH_FUNC, &prevDepthFunc);
        glGetIntegerv(GL_BLEND_SRC_RGB, &prevSrcRgb);
        glGetIntegerv(GL_BLEND_DST_RGB, &prevDstRgb);
        glGetIntegerv(GL_BLEND_SRC_ALPHA, &prevSrcAlpha);
        glGetIntegerv(GL_BLEND_DST_ALPHA, &prevDstAlpha);
        glGetBooleanv(GL_DEPTH_WRITEMASK, &prevDepthMask);

        glEnable(GL_BLEND);
        gGl.blendFuncSeparate(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA, GL_ONE, GL_ONE_MINUS_SRC_ALPHA);
        glDisable(GL_CULL_FACE);
        glEnable(GL_DEPTH_TEST);
        glDepthFunc(GL_LEQUAL);
        glDepthMask(GL_FALSE);

        gGl.useProgram(gRtxSelWireProg);
        GLint locMvp = gGl.getUniformLocation(gRtxSelWireProg, "uMvp");
        GLint locOff = gGl.getUniformLocation(gRtxSelWireProg, "uClipOffset");
        GLint locBias = gGl.getUniformLocation(gRtxSelWireProg, "uDepthBias");
        GLint locCol = gGl.getUniformLocation(gRtxSelWireProg, "uColor");

        const float pxX = 2.0f / static_cast<float>(vw);
        const float pxY = 2.0f / static_cast<float>(vh);

        // 4 cardinal 1px offsets for sleek dark contrast halo around crisp 1px core
        const float haloOffs[4][2] = {
            {-pxX,  0.0f},
            { pxX,  0.0f},
            { 0.0f, -pxY},
            { 0.0f,  pxY},
        };

        auto isVolumeMeshKey = [](unsigned long long key) -> bool {
            auto it = gActiveMeshMap.find(key);
            if (it == gActiveMeshMap.end()) return false;
            const auto& entry = it->second;
            auto isVolBucket = [](int bi) -> bool {
                return bi >= 0 && static_cast<size_t>(bi) < gActiveBuckets.size() &&
                       gActiveBuckets[static_cast<size_t>(bi)] &&
                       gActiveBuckets[static_cast<size_t>(bi)]->params.pbrIsVolume;
            };
            if (isVolBucket(entry.fullBucket)) return true;
            for (const auto& pb : entry.partialBuckets) {
                if (isVolBucket(pb.bucketIdx)) return true;
            }
            return false;
        };

        for (const auto& item : items) {
            MStatus mst;
            MFnMesh fnMesh(item.path, &mst);
            if (!mst) continue;
            const uint32_t nPts = static_cast<uint32_t>(std::max(0, fnMesh.numVertices(&mst)));
            const uint32_t nPolys = static_cast<uint32_t>(std::max(0, fnMesh.numPolygons(&mst)));
            if (!mst || nPts == 0u || nPolys == 0u) continue;
            const float* rawPts = fnMesh.getRawPoints(&mst);
            if (!mst || !rawPts) continue;
            const bool isVolMesh = isVolumeMeshKey(item.key);

            // Exact full-mesh object-space vertex hash (rigid transforms produce identical hash -> zero VBO upload!)
            uint64_t objHash = 0xcbf29ce484222325ULL;
            objHash = rtxHashMix64(objHash, (static_cast<uint64_t>(nPts) << 32) | nPolys);
            objHash = hashRawPointsFast(rawPts, nPts, objHash);

            auto& gpu = gRtxSelWireCache[item.key];
            gpu.lastUsedFrame = gFrameCounter;
            if (!gpu.vao) {
                gGl.genVertexArrays(1, &gpu.vao);
                gGl.genBuffers(1, &gpu.vbo);
                gGl.genBuffers(1, &gpu.ebo);
            }
            gGl.bindVertexArray(gpu.vao);

            bool modeChanged = (gpu.isVolumeMode != isVolMesh);
            bool topoChanged = modeChanged || (gpu.numPts != nPts || gpu.numPolys != nPolys || (!isVolMesh && gpu.indexCount == 0u) || (isVolMesh && gpu.volEdges.empty()));
            bool vertsChanged = topoChanged || (gpu.objVertHash != objHash);

            if (vertsChanged) {
                gGl.bindBuffer(GL_ARRAY_BUFFER, gpu.vbo);
                const GLsizeiptrRP vboBytes = static_cast<GLsizeiptrRP>(nPts) * 3 * sizeof(float);
                if (!topoChanged && gpu.numPts == nPts && gGl.bufferSubData) {
                    gGl.bufferSubData(GL_ARRAY_BUFFER, 0, vboBytes, rawPts);
                } else {
                    gGl.bufferData(GL_ARRAY_BUFFER, vboBytes, rawPts, GL_DYNAMIC_DRAW);
                    gGl.enableVertexAttribArray(0);
                    gGl.vertexAttribPointer(0, 3, GL_FLOAT, GL_FALSE, 3 * sizeof(float), nullptr);
                }
                gpu.objVertHash = objHash;
            }

            MMatrix worldMat = item.path.inclusiveMatrix(&mst);
            if (!mst) worldMat.setToIdentity();

            if (isVolMesh) {
                // Volume mesh (aiStandardVolume): hide dense interior wireframe and render ONLY crisp outer silhouette & hard corners!
                if (topoChanged) {
                    MIntArray polyCounts, polyVerts;
                    if (!fnMesh.getVertices(polyCounts, polyVerts)) {
                        gpu.indexCount = 0u;
                        gpu.volEdges.clear();
                        continue;
                    }
                    const unsigned nP = polyCounts.length();
                    const unsigned nPV = polyVerts.length();
                    gpu.volPolyCounts.resize(nP);
                    gpu.volPolyVerts.resize(nPV);
                    for (unsigned i = 0; i < nP; ++i) gpu.volPolyCounts[i] = polyCounts[i];
                    for (unsigned i = 0; i < nPV; ++i) gpu.volPolyVerts[i] = polyVerts[i];

                    std::unordered_map<uint64_t, size_t> edgeMap;
                    edgeMap.reserve(nPV);
                    gpu.volEdges.clear();
                    gpu.volEdges.reserve(nPV / 2u + 16u);
                    unsigned cursor = 0;
                    for (unsigned f = 0; f < nP; ++f) {
                        unsigned k = static_cast<unsigned>(std::max(0, gpu.volPolyCounts[f]));
                        if (cursor + k > nPV) break;
                        if (k >= 2u) {
                            for (unsigned j = 0; j < k; ++j) {
                                int a = gpu.volPolyVerts[cursor + j];
                                int b = gpu.volPolyVerts[cursor + ((j + 1u) % k)];
                                if (a < 0 || b < 0 || static_cast<uint32_t>(a) >= nPts || static_cast<uint32_t>(b) >= nPts || a == b) continue;
                                uint32_t lo = static_cast<uint32_t>(a < b ? a : b);
                                uint32_t hi = static_cast<uint32_t>(a < b ? b : a);
                                uint64_t ek = (static_cast<uint64_t>(lo) << 32) | static_cast<uint64_t>(hi);
                                auto itE = edgeMap.find(ek);
                                if (itE == edgeMap.end()) {
                                    edgeMap[ek] = gpu.volEdges.size();
                                    gpu.volEdges.push_back({lo, hi, static_cast<int32_t>(f), -1});
                                } else {
                                    auto& ed = gpu.volEdges[itE->second];
                                    if (ed.f1 == -1) ed.f1 = static_cast<int32_t>(f);
                                    else if (ed.f1 != static_cast<int32_t>(f)) ed.f1 = -2;
                                }
                            }
                        }
                        cursor += k;
                    }
                    gpu.numPts = nPts;
                    gpu.numPolys = nPolys;
                    gpu.isVolumeMode = true;
                }

                if (vertsChanged) {
                    const size_t nP = gpu.volPolyCounts.size();
                    const size_t nPV = gpu.volPolyVerts.size();
                    gpu.volFaceNormals.assign(nP * 3u, 0.0f);
                    gpu.volFaceCenters.assign(nP * 3u, 0.0f);
                    size_t cursor = 0;
                    for (size_t f = 0; f < nP; ++f) {
                        size_t k = static_cast<size_t>(std::max(0, gpu.volPolyCounts[f]));
                        if (cursor + k > nPV) break;
                        if (k >= 3u) {
                            float cx = 0.0f, cy = 0.0f, cz = 0.0f;
                            for (size_t j = 0; j < k; ++j) {
                                int vi = gpu.volPolyVerts[cursor + j];
                                cx += rawPts[vi * 3 + 0];
                                cy += rawPts[vi * 3 + 1];
                                cz += rawPts[vi * 3 + 2];
                            }
                            float invK = 1.0f / static_cast<float>(k);
                            gpu.volFaceCenters[f * 3 + 0] = cx * invK;
                            gpu.volFaceCenters[f * 3 + 1] = cy * invK;
                            gpu.volFaceCenters[f * 3 + 2] = cz * invK;

                            int v0 = gpu.volPolyVerts[cursor];
                            float p0x = rawPts[v0 * 3 + 0], p0y = rawPts[v0 * 3 + 1], p0z = rawPts[v0 * 3 + 2];
                            float nx = 0.0f, ny = 0.0f, nz = 0.0f;
                            for (size_t j = 1; j + 1 < k; ++j) {
                                int va = gpu.volPolyVerts[cursor + j];
                                int vb = gpu.volPolyVerts[cursor + j + 1];
                                float ax = rawPts[va * 3 + 0] - p0x, ay = rawPts[va * 3 + 1] - p0y, az = rawPts[va * 3 + 2] - p0z;
                                float bx = rawPts[vb * 3 + 0] - p0x, by = rawPts[vb * 3 + 1] - p0y, bz = rawPts[vb * 3 + 2] - p0z;
                                nx += ay * bz - az * by;
                                ny += az * bx - ax * bz;
                                nz += ax * by - ay * bx;
                            }
                            float len = std::sqrt(nx * nx + ny * ny + nz * nz);
                            if (len > 1e-8f) {
                                float invL = 1.0f / len;
                                gpu.volFaceNormals[f * 3 + 0] = nx * invL;
                                gpu.volFaceNormals[f * 3 + 1] = ny * invL;
                                gpu.volFaceNormals[f * 3 + 2] = nz * invL;
                            }
                        }
                        cursor += k;
                    }
                }

                // Compute view-dependent outer silhouette + sharp corner outline in object space
                MMatrix worldInv = worldMat.inverse();
                float eyeObj[3] = { 0.0f, 0.0f, 0.0f };
                float orthoViewDirObj[3] = { 0.0f, 0.0f, 1.0f };
                if (gRtxCamIsOrtho && gRtxCamBasisValid) {
                    MVector vObj = MVector(-gRtxCamFwd[0], -gRtxCamFwd[1], -gRtxCamFwd[2]) * worldInv;
                    vObj.normalize();
                    orthoViewDirObj[0] = static_cast<float>(vObj.x);
                    orthoViewDirObj[1] = static_cast<float>(vObj.y);
                    orthoViewDirObj[2] = static_cast<float>(vObj.z);
                } else {
                    MPoint pObj = MPoint(gMainEyeVector[0], gMainEyeVector[1], gMainEyeVector[2]) * worldInv;
                    eyeObj[0] = static_cast<float>(pObj.x);
                    eyeObj[1] = static_cast<float>(pObj.y);
                    eyeObj[2] = static_cast<float>(pObj.z);
                }

                std::vector<uint32_t> silIndices;
                silIndices.reserve(gpu.volEdges.size() / 4u + 32u);
                const size_t nFaces = gpu.volFaceNormals.size() / 3u;
                for (const auto& ed : gpu.volEdges) {
                    bool keep = false;
                    if (ed.f0 < 0 || ed.f1 < 0 || static_cast<size_t>(ed.f0) >= nFaces || static_cast<size_t>(ed.f1) >= nFaces) {
                        keep = true; // Open boundary or non-manifold edge
                    } else {
                        const float* n0 = &gpu.volFaceNormals[static_cast<size_t>(ed.f0) * 3u];
                        const float* n1 = &gpu.volFaceNormals[static_cast<size_t>(ed.f1) * 3u];
                        const float nDot = n0[0] * n1[0] + n0[1] * n1[1] + n0[2] * n1[2];
                        if (nDot < 0.5f) {
                            keep = true; // Crisp corner edge (e.g., 12 outer edges of a subdivided box; hides coplanar grid!)
                        } else {
                            float d0 = 0.0f, d1 = 0.0f;
                            if (gRtxCamIsOrtho && gRtxCamBasisValid) {
                                d0 = n0[0] * orthoViewDirObj[0] + n0[1] * orthoViewDirObj[1] + n0[2] * orthoViewDirObj[2];
                                d1 = n1[0] * orthoViewDirObj[0] + n1[1] * orthoViewDirObj[1] + n1[2] * orthoViewDirObj[2];
                            } else {
                                const float* c0 = &gpu.volFaceCenters[static_cast<size_t>(ed.f0) * 3u];
                                const float* c1 = &gpu.volFaceCenters[static_cast<size_t>(ed.f1) * 3u];
                                d0 = n0[0] * (eyeObj[0] - c0[0]) + n0[1] * (eyeObj[1] - c0[1]) + n0[2] * (eyeObj[2] - c0[2]);
                                d1 = n1[0] * (eyeObj[0] - c1[0]) + n1[1] * (eyeObj[1] - c1[1]) + n1[2] * (eyeObj[2] - c1[2]);
                            }
                            if ((d0 >= 0.0f) != (d1 >= 0.0f)) {
                                keep = true; // Exact outer silhouette contour!
                            }
                        }
                    }
                    if (keep) {
                        silIndices.push_back(ed.a);
                        silIndices.push_back(ed.b);
                    }
                }
                gGl.bindBuffer(GL_ELEMENT_ARRAY_BUFFER, gpu.ebo);
                gGl.bufferData(
                    GL_ELEMENT_ARRAY_BUFFER,
                    static_cast<GLsizeiptrRP>(silIndices.size() * sizeof(uint32_t)),
                    silIndices.empty() ? nullptr : silIndices.data(),
                    GL_DYNAMIC_DRAW
                );
                gpu.indexCount = static_cast<uint32_t>(silIndices.size());
            } else if (topoChanged) {
                gpu.volEdges.clear();
                gpu.volPolyCounts.clear();
                gpu.volPolyVerts.clear();
                gpu.volFaceNormals.clear();
                gpu.volFaceCenters.clear();
                MIntArray polyCounts, polyVerts;
                if (!fnMesh.getVertices(polyCounts, polyVerts)) {
                    gpu.indexCount = 0u;
                    continue;
                }
                const unsigned nP = polyCounts.length();
                const unsigned nPV = polyVerts.length();
                std::vector<int> pc(nP), pv(nPV);
                if (nP) polyCounts.get(pc.data());
                if (nPV) polyVerts.get(pv.data());
                const int* pPc = pc.data();
                const int* pPv = pv.data();

                std::vector<uint32_t> indices;
                if (nPV >= 8192u) {
                    // Parallel 64-bucket radix partition + parallel sort/dedup on gWorkerPool (~15-25x faster on 400K+ faces!)
                    constexpr uint32_t kBuckets = 64u;
                    std::vector<uint64_t> buckets[kBuckets];
                    const size_t estPerBucket = (static_cast<size_t>(nPV) / kBuckets) + 64u;
                    for (uint32_t bi = 0u; bi < kBuckets; ++bi) buckets[bi].reserve(estPerBucket);
                    unsigned cursor = 0;
                    for (unsigned f = 0; f < nP; ++f) {
                        unsigned k = static_cast<unsigned>(std::max(0, pPc[f]));
                        if (cursor + k > nPV) break;
                        if (k >= 2u) {
                            for (unsigned j = 0; j < k; ++j) {
                                int a = pPv[cursor + j];
                                int b = pPv[cursor + ((j + 1u == k) ? 0u : (j + 1u))];
                                if (a < 0 || b < 0 || static_cast<uint32_t>(a) >= nPts || static_cast<uint32_t>(b) >= nPts || a == b) continue;
                                uint32_t lo = static_cast<uint32_t>(a < b ? a : b);
                                uint32_t hi = static_cast<uint32_t>(a < b ? b : a);
                                buckets[lo & (kBuckets - 1u)].push_back((static_cast<uint64_t>(lo) << 32) | static_cast<uint64_t>(hi));
                            }
                        }
                        cursor += k;
                    }
                    gWorkerPool.parallelFor(kBuckets, [&](uint32_t bi) {
                        auto& bk = buckets[bi];
                        std::sort(bk.begin(), bk.end());
                        bk.erase(std::unique(bk.begin(), bk.end()), bk.end());
                    });
                    size_t offsets[kBuckets + 1u] = {};
                    for (uint32_t bi = 0u; bi < kBuckets; ++bi) {
                        offsets[bi + 1u] = offsets[bi] + buckets[bi].size();
                    }
                    indices.resize(offsets[kBuckets] * 2u);
                    uint32_t* outIdx = indices.data();
                    gWorkerPool.parallelFor(kBuckets, [&](uint32_t bi) {
                        const auto& bk = buckets[bi];
                        uint32_t* dst = outIdx + offsets[bi] * 2u;
                        for (size_t ei = 0; ei < bk.size(); ++ei) {
                            uint64_t ek = bk[ei];
                            dst[ei * 2u + 0u] = static_cast<uint32_t>(ek >> 32);
                            dst[ei * 2u + 1u] = static_cast<uint32_t>(ek & 0xffffffffu);
                        }
                    });
                } else {
                    std::vector<uint64_t> edgeKeys;
                    edgeKeys.reserve(nPV);
                    unsigned cursor = 0;
                    for (unsigned f = 0; f < nP; ++f) {
                        unsigned k = static_cast<unsigned>(std::max(0, pPc[f]));
                        if (cursor + k > nPV) break;
                        if (k >= 2u) {
                            for (unsigned j = 0; j < k; ++j) {
                                int a = pPv[cursor + j];
                                int b = pPv[cursor + ((j + 1u == k) ? 0u : (j + 1u))];
                                if (a < 0 || b < 0 || static_cast<uint32_t>(a) >= nPts || static_cast<uint32_t>(b) >= nPts || a == b) continue;
                                uint32_t lo = static_cast<uint32_t>(a < b ? a : b);
                                uint32_t hi = static_cast<uint32_t>(a < b ? b : a);
                                edgeKeys.push_back((static_cast<uint64_t>(lo) << 32) | static_cast<uint64_t>(hi));
                            }
                        }
                        cursor += k;
                    }
                    std::sort(edgeKeys.begin(), edgeKeys.end());
                    edgeKeys.erase(std::unique(edgeKeys.begin(), edgeKeys.end()), edgeKeys.end());
                    indices.reserve(edgeKeys.size() * 2u);
                    for (uint64_t ek : edgeKeys) {
                        indices.push_back(static_cast<uint32_t>(ek >> 32));
                        indices.push_back(static_cast<uint32_t>(ek & 0xffffffffu));
                    }
                }
                gGl.bindBuffer(GL_ELEMENT_ARRAY_BUFFER, gpu.ebo);
                gGl.bufferData(
                    GL_ELEMENT_ARRAY_BUFFER,
                    static_cast<GLsizeiptrRP>(indices.size() * sizeof(uint32_t)),
                    indices.empty() ? nullptr : indices.data(),
                    GL_STATIC_DRAW
                );
                gpu.numPts = nPts;
                gpu.numPolys = nPolys;
                gpu.indexCount = static_cast<uint32_t>(indices.size());
                gpu.isVolumeMode = false;
            }

            if (gpu.indexCount == 0u) continue;

            MMatrix mvp = worldMat * viewProj;
            float mvpF[16];
            for (int r = 0; r < 4; ++r) {
                for (int c = 0; c < 4; ++c) {
                    mvpF[r * 4 + c] = static_cast<float>(mvp(r, c));
                }
            }
            gGl.uniformMatrix4fv(locMvp, 1, GL_FALSE, mvpF);

            // Pass 1: Sleek dark 1px contrast halo so wireframe stays crisp even on sunlit HDR white marble
            gGl.uniform1f(locBias, 6.0e-5f);
            gGl.uniform4f(locCol, 0.01f, 0.015f, 0.02f, 0.56f);
            for (int h = 0; h < 4; ++h) {
                gGl.uniform2f(locOff, haloOffs[h][0], haloOffs[h][1]);
                glDrawElements(GL_LINES, static_cast<GLsizei>(gpu.indexCount), GL_UNSIGNED_INT, nullptr);
            }

            // Pass 2: Razor-sharp 1px HDR-linear neon-green (lead) or luminous cyan-white (secondary) core
            gGl.uniform1f(locBias, 9.0e-5f);
            gGl.uniform2f(locOff, 0.0f, 0.0f);
            if (item.isLead) {
                gGl.uniform4f(locCol, 0.08f, 2.20f, 0.28f, 0.96f);
            } else {
                gGl.uniform4f(locCol, 0.78f, 1.45f, 1.70f, 0.92f);
            }
            glDrawElements(GL_LINES, static_cast<GLsizei>(gpu.indexCount), GL_UNSIGNED_INT, nullptr);
        }

        // Periodically evict stale entries from selection wireframe GPU cache
        if (gRtxSelWireCache.size() > 256u) {
            for (auto it = gRtxSelWireCache.begin(); it != gRtxSelWireCache.end(); ) {
                if (gFrameCounter - it->second.lastUsedFrame > 600u) {
                    if (it->second.ebo) gGl.deleteBuffers(1, &it->second.ebo);
                    if (it->second.vbo) gGl.deleteBuffers(1, &it->second.vbo);
                    if (it->second.vao) gGl.deleteVertexArrays(1, &it->second.vao);
                    it = gRtxSelWireCache.erase(it);
                } else {
                    ++it;
                }
            }
        }

        // Restore OpenGL state cleanly
        gGl.bindVertexArray(static_cast<GLuint>(prevVao));
        gGl.bindBuffer(GL_ARRAY_BUFFER, static_cast<GLuint>(prevVbo));
        gGl.bindBuffer(GL_ELEMENT_ARRAY_BUFFER, static_cast<GLuint>(prevEbo));
        gGl.useProgram(static_cast<GLuint>(prevProg));
        gGl.blendFuncSeparate(
            static_cast<GLenum>(prevSrcRgb), static_cast<GLenum>(prevDstRgb),
            static_cast<GLenum>(prevSrcAlpha), static_cast<GLenum>(prevDstAlpha)
        );
        if (prevBlend) glEnable(GL_BLEND); else glDisable(GL_BLEND);
        if (prevDepth) glEnable(GL_DEPTH_TEST); else glDisable(GL_DEPTH_TEST);
        if (prevCull) glEnable(GL_CULL_FACE); else glDisable(GL_CULL_FACE);
        glDepthFunc(static_cast<GLenum>(prevDepthFunc));
        glDepthMask(prevDepthMask);
        gFrameProf.selWireMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tWireStart).count();

        return MS::kSuccess;
    }
};

struct CameraGateOverlayState {
    bool anyVisible = false;
    bool drawMask = false;
    bool drawFilmGate = false;
    bool drawResGate = false;
    bool drawSafeAction = false;
    bool drawSafeTitle = false;
    float maskColor[4] = { 0.5f, 0.5f, 0.5f, 0.7f };
    float filmRect[4] = { -1.0f, 1.0f, -1.0f, 1.0f }; // L, R, B, T in NDC
    float resRect[4]  = { -1.0f, 1.0f, -1.0f, 1.0f }; // L, R, B, T in NDC
    float activeRect[4] = { -1.0f, 1.0f, -1.0f, 1.0f }; // Active gate used by mask / safe frames
};

static double gCachedDeviceAspectRatio = 16.0 / 9.0;
static uint64_t gCachedDeviceAspectFrame = 0u;
static bool gCachedDeviceAspectValid = false;

static double queryDefaultDeviceAspectRatio() {
    if (gCachedDeviceAspectValid && (isPlaybackActive() || (gFrameCounter - gCachedDeviceAspectFrame) < 30u)) {
        return gCachedDeviceAspectRatio;
    }
    MSelectionList sel;
    if (MGlobal::getSelectionListByName("defaultResolution", sel) && sel.length() > 0) {
        MObject obj;
        if (sel.getDependNode(0, obj) && !obj.isNull()) {
            MStatus st;
            MFnDependencyNode fn(obj, &st);
            if (st) {
                MPlug pDar = fn.findPlug("deviceAspectRatio", true, &st);
                if (st) {
                    double dar = pDar.asDouble(&st);
                    if (st && dar > 1e-4 && dar < 100.0) {
                        gCachedDeviceAspectRatio = dar;
                        gCachedDeviceAspectFrame = gFrameCounter;
                        gCachedDeviceAspectValid = true;
                        return dar;
                    }
                }
            }
        }
    }
    return gCachedDeviceAspectRatio;
}

static bool activeCameraHasGateDisplay() {
    if (!gHasMainCam || !gMainCam.mCameraPath.isValid()) return false;
    MStatus st;
    MFnCamera fnCam(gMainCam.mCameraPath, &st);
    if (!st) return false;
    if (fnCam.isDisplayFilmGate()) return true;
    MPlug pDr = fnCam.findPlug("displayResolution", true, &st);
    if (st && pDr.asBool()) return true;
    MPlug pSa = fnCam.findPlug("displaySafeAction", true, &st);
    if (st && pSa.asBool()) return true;
    MPlug pSt = fnCam.findPlug("displaySafeTitle", true, &st);
    if (st && pSt.asBool()) return true;
    return false;
}

static bool queryCameraGateOverlay(const MDagPath& camPath, int vw, int vh, CameraGateOverlayState& out) {
    out = CameraGateOverlayState{};
    if (!camPath.isValid() || vw <= 0 || vh <= 0) return false;
    MStatus st;
    MFnCamera fnCam(camPath, &st);
    if (!st) return false;

    const bool dispFilm = fnCam.isDisplayFilmGate();
    bool dispRes = false;
    bool dispSafeAct = false;
    bool dispSafeTit = false;
    {
        MPlug pDr = fnCam.findPlug("displayResolution", true, &st);
        if (st) dispRes = pDr.asBool();
        MPlug pSa = fnCam.findPlug("displaySafeAction", true, &st);
        if (st) dispSafeAct = pSa.asBool();
        MPlug pSt = fnCam.findPlug("displaySafeTitle", true, &st);
        if (st) dispSafeTit = pSt.asBool();
    }
    const bool dispMask = fnCam.isDisplayGateMask() && (dispFilm || dispRes);
    if (!dispFilm && !dispRes && !dispMask && !dispSafeAct && !dispSafeTit) {
        return false;
    }

    const double portAspect = static_cast<double>(vw) / static_cast<double>(vh);
    const double devAspect = queryDefaultDeviceAspectRatio();
    double vL = 0.0, vR = 0.0, vB = 0.0, vT = 0.0;
    if (!fnCam.getViewingFrustum(portAspect, vL, vR, vB, vT, true, true, true)) {
        return false;
    }
    const double vW = vR - vL;
    const double vH = vT - vB;
    if (std::fabs(vW) < 1e-9 || std::fabs(vH) < 1e-9) {
        return false;
    }

    auto mapRectToNdc = [&](double gL, double gR, double gB, double gT, float dst[4]) {
        dst[0] = static_cast<float>(2.0 * (gL - vL) / vW - 1.0);
        dst[1] = static_cast<float>(2.0 * (gR - vL) / vW - 1.0);
        dst[2] = static_cast<float>(2.0 * (gB - vB) / vH - 1.0);
        dst[3] = static_cast<float>(2.0 * (gT - vB) / vH - 1.0);
    };

    bool hasFilmRect = false;
    bool hasResRect = false;
    {
        // Calling getRenderingFrustum(filmAspect) uses the exact same frustum coordinate space,
        // film-offset sign, preScale/postScale/cameraScale as getViewingFrustum & getRenderingFrustum!
        const double hAp = fnCam.horizontalFilmAperture(&st);
        const double vAp = fnCam.verticalFilmAperture(&st);
        const double filmAspect = (hAp > 1e-6 && vAp > 1e-6) ? (hAp / vAp) : fnCam.aspectRatio(&st);
        double fL = 0.0, fR = 0.0, fB = 0.0, fT = 0.0;
        if (filmAspect > 1e-4 && fnCam.getRenderingFrustum(filmAspect, fL, fR, fB, fT) &&
            (fR - fL) > 1e-9 && (fT - fB) > 1e-9) {
            mapRectToNdc(fL, fR, fB, fT, out.filmRect);
            hasFilmRect = true;
        }
    }
    {
        double rL = 0.0, rR = 0.0, rB = 0.0, rT = 0.0;
        if (fnCam.getRenderingFrustum(devAspect, rL, rR, rB, rT) && (rR - rL) > 1e-9 && (rT - rB) > 1e-9) {
            mapRectToNdc(rL, rR, rB, rT, out.resRect);
            hasResRect = true;
        }
    }
    if (!hasFilmRect && !hasResRect) return false;
    if (!hasFilmRect) std::memcpy(out.filmRect, out.resRect, sizeof(out.filmRect));
    if (!hasResRect) std::memcpy(out.resRect, out.filmRect, sizeof(out.resRect));

    // Resolution gate takes precedence over film gate for Gate Mask / Safe frames (exact Maya VP2 behavior)
    if (dispRes) {
        std::memcpy(out.activeRect, out.resRect, sizeof(out.activeRect));
    } else {
        std::memcpy(out.activeRect, out.filmRect, sizeof(out.activeRect));
    }

    if (dispMask) {
        MPlug pOp = fnCam.findPlug("displayGateMaskOpacity", true, &st);
        if (st) out.maskColor[3] = std::clamp(pOp.asFloat(), 0.0f, 1.0f);
        MPlug pCol = fnCam.findPlug("displayGateMaskColor", true, &st);
        if (st && pCol.isCompound() && pCol.numChildren() >= 3) {
            out.maskColor[0] = std::clamp(pCol.child(0).asFloat(), 0.0f, 1.0f);
            out.maskColor[1] = std::clamp(pCol.child(1).asFloat(), 0.0f, 1.0f);
            out.maskColor[2] = std::clamp(pCol.child(2).asFloat(), 0.0f, 1.0f);
        }
    }

    out.drawFilmGate = dispFilm;
    out.drawResGate = dispRes;
    out.drawMask = dispMask && (out.maskColor[3] > 1e-4f);
    out.drawSafeAction = dispSafeAct;
    out.drawSafeTitle = dispSafeTit;
    out.anyVisible = out.drawFilmGate || out.drawResGate || out.drawMask || out.drawSafeAction || out.drawSafeTitle;
    return out.anyVisible;
}

// Ultra-fast pure OpenGL non-mesh UI overlay pass (~0.08-0.2ms, ZERO MSceneRender!):
// Avoids Maya VP2's global MSceneRender DAG/instancer re-evaluation stall (~85-92ms/frame
// that permanently activates after any VP2 panel—such as Spacebar 4-panel view—renders once!).
class RtxFastOverlayPass : public MUserRenderOperation {
public:
    RtxFastOverlayPass() : MUserRenderOperation("ReaPencil_fast_overlay") {}
    const MCameraOverride* cameraOverride() override {
        return gHasMainCam ? &gMainCam : nullptr;
    }

    MStatus execute(const MDrawContext& context) override {
        if (context.getSelectionInfo() != nullptr) return MS::kSuccess;
        auto tStart = std::chrono::steady_clock::now();
        if (!ensureRtxSelWirePipeline()) {
            gFrameProf.ovPassMs = 0.0;
            return MS::kSuccess;
        }

        int ox = 0, oy = 0, vw = 0, vh = 0;
        context.getViewportDimensions(ox, oy, vw, vh);
        if (vw <= 0 || vh <= 0) {
            gFrameProf.ovPassMs = 0.0;
            return MS::kSuccess;
        }

        MStatus st;
        MMatrix viewProj = context.getMatrix(MFrameContext::kViewProjMtx, &st);
        if (!st) {
            gFrameProf.ovPassMs = 0.0;
            return MS::kSuccess;
        }

        const MUint64 vpExcl = context.objectTypeExclusions();
        const bool drawGrid = ((vpExcl & MFrameContext::kExcludeGrid) == 0ull);
        const bool drawCams = ((vpExcl & MFrameContext::kExcludeCameras) == 0ull);
        const bool drawLights = ((vpExcl & MFrameContext::kExcludeLights) == 0ull);
        const bool drawLocs = ((vpExcl & MFrameContext::kExcludeLocators) == 0ull);
        const bool drawJoints = ((vpExcl & MFrameContext::kExcludeJoints) == 0ull);
        const bool drawCurves = ((vpExcl & MFrameContext::kExcludeNurbsCurves) == 0ull);

        if (!gFastGridParamsCached || (!isPlaybackActive() && (gFrameCounter - gFastGridCacheFrame) >= 120u)) {
            double sz = 12.0, sp = 5.0;
            int divs = 5;
            if (MGlobal::executeCommand("grid -q -size", sz, false, false) && sz > 0.0) {
                gFastGridSize = std::clamp(sz, 1.0, 10000.0);
            }
            if (MGlobal::executeCommand("grid -q -spacing", sp, false, false) && sp > 0.0) {
                gFastGridSpacing = std::clamp(sp, 0.05, gFastGridSize);
            }
            if (MGlobal::executeCommand("grid -q -divisions", divs, false, false) && divs > 0) {
                gFastGridDivisions = std::clamp(divs, 1, 20);
            }
            gFastGridParamsCached = true;
            gFastGridCacheFrame = gFrameCounter;
        }

        auto pushSeg = [](std::vector<float>& dst, float x0, float y0, float z0, float x1, float y1, float z1) {
            dst.push_back(x0); dst.push_back(y0); dst.push_back(z0);
            dst.push_back(x1); dst.push_back(y1); dst.push_back(z1);
        };
        auto xformPt = [](const MMatrix& m, float x, float y, float z, float out[3]) {
            out[0] = static_cast<float>(x * m(0, 0) + y * m(1, 0) + z * m(2, 0) + m(3, 0));
            out[1] = static_cast<float>(x * m(0, 1) + y * m(1, 1) + z * m(2, 1) + m(3, 1));
            out[2] = static_cast<float>(x * m(0, 2) + y * m(1, 2) + z * m(2, 2) + m(3, 2));
        };
        auto pushSegM = [&](std::vector<float>& dst, const MMatrix& m, float x0, float y0, float z0, float x1, float y1, float z1) {
            float a[3], b[3];
            xformPt(m, x0, y0, z0, a);
            xformPt(m, x1, y1, z1, b);
            pushSeg(dst, a[0], a[1], a[2], b[0], b[1], b[2]);
        };

        std::vector<float> gridSub, gridMain, gridAxis, camLines, lightLines, locLines, curveLines;

        if (drawGrid) {
            const float half = static_cast<float>(gFastGridSize);
            const double step = std::max(gFastGridSpacing / static_cast<double>(std::max(gFastGridDivisions, 1)), gFastGridSize / 120.0);
            const int nLines = std::clamp(static_cast<int>(std::floor(gFastGridSize / step + 1e-4)), 1, 120);
            pushSeg(gridAxis, -half, 0.0f, 0.0f, half, 0.0f, 0.0f);
            pushSeg(gridAxis, 0.0f, 0.0f, -half, 0.0f, 0.0f, half);
            for (int i = 1; i <= nLines; ++i) {
                const float p = static_cast<float>(i * step);
                if (p > half + 1e-3f) break;
                const bool isMajor = (gFastGridDivisions <= 1) || ((i % gFastGridDivisions) == 0);
                std::vector<float>& target = isMajor ? gridMain : gridSub;
                pushSeg(target, -half, 0.0f,  p,  half, 0.0f,  p);
                pushSeg(target, -half, 0.0f, -p,  half, 0.0f, -p);
                pushSeg(target,  p, 0.0f, -half,  p, 0.0f,  half);
                pushSeg(target, -p, 0.0f, -half, -p, 0.0f,  half);
            }
        }

        const MSelectionList& activeOv = gOverlayUseDirectCache ? gOverlayNonMeshCache : gOverlayFrameSet;
        const MObject activeCamNode = gHasMainCam ? gMainCam.mCameraPath.node() : MObject::kNullObj;
        const unsigned nOv = activeOv.length();
        for (unsigned i = 0u; i < nOv; ++i) {
            MDagPath dp;
            if (!activeOv.getDagPath(i, dp) || !dp.isValid()) continue;
            MStatus visSt;
            if (!dp.isVisible(&visSt) || !visSt) continue;
            const MObject obj = dp.node();

            if (drawCams && obj.hasFn(MFn::kCamera)) {
                if (!activeCamNode.isNull() && obj == activeCamNode) continue;
                MStatus mSt;
                MMatrix wm = dp.inclusiveMatrix(&mSt);
                if (!mSt) continue;
                const float s = 0.65f;
                // Compact camera frustum pyramid pointing along local -Z
                pushSegM(camLines, wm,  0,  0,  0, -s, -s * 0.6f, -s * 1.5f);
                pushSegM(camLines, wm,  0,  0,  0,  s, -s * 0.6f, -s * 1.5f);
                pushSegM(camLines, wm,  0,  0,  0,  s,  s * 0.6f, -s * 1.5f);
                pushSegM(camLines, wm,  0,  0,  0, -s,  s * 0.6f, -s * 1.5f);
                pushSegM(camLines, wm, -s, -s * 0.6f, -s * 1.5f,  s, -s * 0.6f, -s * 1.5f);
                pushSegM(camLines, wm,  s, -s * 0.6f, -s * 1.5f,  s,  s * 0.6f, -s * 1.5f);
                pushSegM(camLines, wm,  s,  s * 0.6f, -s * 1.5f, -s,  s * 0.6f, -s * 1.5f);
                pushSegM(camLines, wm, -s,  s * 0.6f, -s * 1.5f, -s, -s * 0.6f, -s * 1.5f);
            } else if (drawLights && obj.hasFn(MFn::kLight)) {
                MStatus mSt;
                MMatrix wm = dp.inclusiveMatrix(&mSt);
                if (!mSt) continue;
                const float r = 0.55f;
                pushSegM(lightLines, wm, -r, 0, 0, r, 0, 0);
                pushSegM(lightLines, wm, 0, -r, 0, 0, r, 0);
                pushSegM(lightLines, wm, 0, 0, 0, 0, 0, -r * 2.2f);
            } else if (drawJoints && obj.hasFn(MFn::kJoint)) {
                MStatus mSt;
                MMatrix wm = dp.inclusiveMatrix(&mSt);
                if (!mSt) continue;
                const float r = 0.35f;
                pushSegM(locLines, wm, -r, 0, 0, r, 0, 0);
                pushSegM(locLines, wm, 0, -r, 0, 0, r, 0);
                pushSegM(locLines, wm, 0, 0, -r, 0, 0, r);
                if (dp.length() > 1) {
                    MDagPath parentDp = dp;
                    if (parentDp.pop() && parentDp.node().hasFn(MFn::kJoint)) {
                        MStatus pmSt;
                        MMatrix pwm = parentDp.inclusiveMatrix(&pmSt);
                        if (pmSt) {
                            pushSeg(
                                locLines,
                                static_cast<float>(pwm(3, 0)), static_cast<float>(pwm(3, 1)), static_cast<float>(pwm(3, 2)),
                                static_cast<float>(wm(3, 0)), static_cast<float>(wm(3, 1)), static_cast<float>(wm(3, 2))
                            );
                        }
                    }
                }
            } else if (drawCurves && obj.hasFn(MFn::kNurbsCurve)) {
                MStatus cSt;
                MFnNurbsCurve fnCurve(dp, &cSt);
                if (!cSt) continue;
                double tMin = 0.0, tMax = 0.0;
                if (!fnCurve.getKnotDomain(tMin, tMax) || tMax <= tMin) continue;
                const int nSegs = std::clamp(fnCurve.numSpans() * 3, 8, 32);
                MPoint prevPt;
                bool hasPrev = false;
                for (int si = 0; si <= nSegs; ++si) {
                    const double u = tMin + (tMax - tMin) * (static_cast<double>(si) / static_cast<double>(nSegs));
                    MPoint pt;
                    if (!fnCurve.getPointAtParam(u, pt, MSpace::kWorld)) continue;
                    if (hasPrev) {
                        pushSeg(
                            curveLines,
                            static_cast<float>(prevPt.x), static_cast<float>(prevPt.y), static_cast<float>(prevPt.z),
                            static_cast<float>(pt.x), static_cast<float>(pt.y), static_cast<float>(pt.z)
                        );
                    }
                    prevPt = pt;
                    hasPrev = true;
                }
            } else if (drawLocs && (obj.hasFn(MFn::kLocator) || obj.hasFn(MFn::kPluginLocatorNode))) {
                MStatus mSt;
                MMatrix wm = dp.inclusiveMatrix(&mSt);
                if (!mSt) continue;
                const float r = 0.5f;
                pushSegM(locLines, wm, -r, 0, 0, r, 0, 0);
                pushSegM(locLines, wm, 0, -r, 0, 0, r, 0);
                pushSegM(locLines, wm, 0, 0, -r, 0, 0, r);
            }
        }

        const bool drawHudGates = ((vpExcl & MFrameContext::kExcludeHUD) == 0ull);
        CameraGateOverlayState camGate;
        if (gHasMainCam && drawHudGates) {
            queryCameraGateOverlay(gMainCam.mCameraPath, vw, vh, camGate);
        }

        const size_t totalFloats = gridSub.size() + gridMain.size() + gridAxis.size()
                                 + camLines.size() + lightLines.size() + locLines.size() + curveLines.size();
        if (totalFloats == 0u && !camGate.anyVisible) {
            gFrameProf.ovPassMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tStart).count();
            return MS::kSuccess;
        }

        struct DrawBucket {
            GLint firstVert;
            GLsizei vertCount;
            float rgba[4];
        };
        std::vector<float> allVerts;
        allVerts.reserve(totalFloats);
        DrawBucket buckets[7] = {};
        int nBuckets = 0;
        auto addBucket = [&](const std::vector<float>& src, float r, float g, float b, float a) {
            if (src.size() < 6u) return;
            DrawBucket& bk = buckets[nBuckets++];
            bk.firstVert = static_cast<GLint>(allVerts.size() / 3u);
            bk.vertCount = static_cast<GLsizei>(src.size() / 3u);
            bk.rgba[0] = r; bk.rgba[1] = g; bk.rgba[2] = b; bk.rgba[3] = a;
            allVerts.insert(allVerts.end(), src.begin(), src.end());
        };
        addBucket(gridSub,    0.26f, 0.26f, 0.26f, 0.42f);
        addBucket(gridMain,   0.18f, 0.18f, 0.18f, 0.62f);
        addBucket(gridAxis,   0.04f, 0.04f, 0.04f, 0.85f);
        addBucket(camLines,   0.24f, 0.36f, 0.48f, 0.78f);
        addBucket(lightLines, 0.52f, 0.46f, 0.22f, 0.78f);
        addBucket(locLines,   0.24f, 0.68f, 0.40f, 0.85f);
        addBucket(curveLines, 0.14f, 0.32f, 0.72f, 0.85f);

        GLint prevProg = 0, prevVao = 0, prevVbo = 0, prevDepthFunc = GL_LESS;
        GLint prevViewport[4] = { ox, oy, vw, vh };
        GLint prevSrcRgb = GL_SRC_ALPHA, prevDstRgb = GL_ONE_MINUS_SRC_ALPHA;
        GLint prevSrcAlpha = GL_SRC_ALPHA, prevDstAlpha = GL_ONE_MINUS_SRC_ALPHA;
        GLboolean prevBlend = glIsEnabled(GL_BLEND);
        GLboolean prevDepth = glIsEnabled(GL_DEPTH_TEST);
        GLboolean prevCull = glIsEnabled(GL_CULL_FACE);
        GLboolean prevScissor = glIsEnabled(GL_SCISSOR_TEST);
        GLboolean prevDepthMask = GL_TRUE;
        glGetIntegerv(GL_CURRENT_PROGRAM, &prevProg);
        glGetIntegerv(GL_VERTEX_ARRAY_BINDING, &prevVao);
        glGetIntegerv(GL_ARRAY_BUFFER_BINDING, &prevVbo);
        glGetIntegerv(GL_VIEWPORT, prevViewport);
        glGetIntegerv(GL_DEPTH_FUNC, &prevDepthFunc);
        glGetIntegerv(GL_BLEND_SRC_RGB, &prevSrcRgb);
        glGetIntegerv(GL_BLEND_DST_RGB, &prevDstRgb);
        glGetIntegerv(GL_BLEND_SRC_ALPHA, &prevSrcAlpha);
        glGetIntegerv(GL_BLEND_DST_ALPHA, &prevDstAlpha);
        glGetBooleanv(GL_DEPTH_WRITEMASK, &prevDepthMask);

        if (!gFastOvVao) gGl.genVertexArrays(1, &gFastOvVao);
        if (!gFastOvVbo) gGl.genBuffers(1, &gFastOvVbo);
        gGl.bindVertexArray(gFastOvVao);
        gGl.bindBuffer(GL_ARRAY_BUFFER, gFastOvVbo);

        if (prevScissor) glDisable(GL_SCISSOR_TEST);
        glViewport(ox, oy, vw, vh);
        glEnable(GL_BLEND);
        gGl.blendFuncSeparate(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA, GL_ONE, GL_ONE_MINUS_SRC_ALPHA);
        glDisable(GL_CULL_FACE);
        glDepthMask(GL_FALSE);

        gGl.useProgram(gRtxSelWireProg);
        GLint locMvp = gGl.getUniformLocation(gRtxSelWireProg, "uMvp");
        GLint locOff = gGl.getUniformLocation(gRtxSelWireProg, "uClipOffset");
        GLint locBias = gGl.getUniformLocation(gRtxSelWireProg, "uDepthBias");
        GLint locCol = gGl.getUniformLocation(gRtxSelWireProg, "uColor");

        if (!allVerts.empty()) {
            gGl.bufferData(GL_ARRAY_BUFFER, static_cast<GLsizeiptrRP>(allVerts.size() * sizeof(float)), allVerts.data(), GL_DYNAMIC_DRAW);
            gGl.enableVertexAttribArray(0);
            gGl.vertexAttribPointer(0, 3, GL_FLOAT, GL_FALSE, 3 * sizeof(float), nullptr);

            glEnable(GL_DEPTH_TEST);
            glDepthFunc(GL_LEQUAL);

            float vpF[16];
            for (int r = 0; r < 4; ++r) {
                for (int c = 0; c < 4; ++c) {
                    vpF[r * 4 + c] = static_cast<float>(viewProj(r, c));
                }
            }
            gGl.uniformMatrix4fv(locMvp, 1, GL_FALSE, vpF);
            gGl.uniform2f(locOff, 0.0f, 0.0f);
            gGl.uniform1f(locBias, 2.5e-5f);

            for (int bi = 0; bi < nBuckets; ++bi) {
                const auto& bk = buckets[bi];
                gGl.uniform4f(locCol, bk.rgba[0], bk.rgba[1], bk.rgba[2], bk.rgba[3]);
                glDrawArrays(GL_LINES, bk.firstVert, bk.vertCount);
            }
        }

        // Draw 2D screen-space Maya Camera Gate Mask / Resolution Gate / Film Gate / Safe Action / Safe Title
        // so camera gates never disappear during timeline scrubbing, playback, or DLSS-FG sub-frames!
        if (camGate.anyVisible) {
            glDisable(GL_DEPTH_TEST);
            static const float kIdentityMvp[16] = {
                1.0f, 0.0f, 0.0f, 0.0f,
                0.0f, 1.0f, 0.0f, 0.0f,
                0.0f, 0.0f, 1.0f, 0.0f,
                0.0f, 0.0f, 0.0f, 1.0f
            };
            gGl.uniformMatrix4fv(locMvp, 1, GL_FALSE, kIdentityMvp);
            gGl.uniform2f(locOff, 0.0f, 0.0f);
            gGl.uniform1f(locBias, 0.0f);

            std::vector<float> gateVerts;
            gateVerts.reserve(160);
            auto pushQuad2D = [&](float x0, float y0, float x1, float y1) {
                if (x1 <= x0 || y1 <= y0) return;
                const float tri[18] = {
                    x0, y0, 0.0f,  x1, y0, 0.0f,  x1, y1, 0.0f,
                    x0, y0, 0.0f,  x1, y1, 0.0f,  x0, y1, 0.0f
                };
                gateVerts.insert(gateVerts.end(), tri, tri + 18);
            };
            auto pushRectLines2D = [&](float x0, float y0, float x1, float y1) {
                const float seg[24] = {
                    x0, y0, 0.0f,  x1, y0, 0.0f,
                    x1, y0, 0.0f,  x1, y1, 0.0f,
                    x1, y1, 0.0f,  x0, y1, 0.0f,
                    x0, y1, 0.0f,  x0, y0, 0.0f
                };
                gateVerts.insert(gateVerts.end(), seg, seg + 24);
            };

            GLint maskFirst = 0, maskCount = 0;
            if (camGate.drawMask) {
                const float gl = std::clamp(camGate.activeRect[0], -1.0f, 1.0f);
                const float gr = std::clamp(camGate.activeRect[1], -1.0f, 1.0f);
                const float gb = std::clamp(camGate.activeRect[2], -1.0f, 1.0f);
                const float gt = std::clamp(camGate.activeRect[3], -1.0f, 1.0f);
                maskFirst = static_cast<GLint>(gateVerts.size() / 3u);
                // Top strip, bottom strip, left strip, right strip outside the active gate
                pushQuad2D(-1.0f, gt, 1.0f, 1.0f);
                pushQuad2D(-1.0f, -1.0f, 1.0f, gb);
                pushQuad2D(-1.0f, gb, gl, gt);
                pushQuad2D(gr, gb, 1.0f, gt);
                maskCount = static_cast<GLsizei>(gateVerts.size() / 3u) - maskFirst;
            }

            GLint linesFirst = static_cast<GLint>(gateVerts.size() / 3u);
            // Match native Maya VP2 appearance: when Gate Mask is active, the mask cutout itself forms the active
            // gate boundary (no extra bright hairline), while distinct secondary gates & safe frames draw thin borders.
            const bool filmDiffersRes =
                (std::fabs(camGate.filmRect[0] - camGate.resRect[0]) > 2e-3f ||
                 std::fabs(camGate.filmRect[1] - camGate.resRect[1]) > 2e-3f ||
                 std::fabs(camGate.filmRect[2] - camGate.resRect[2]) > 2e-3f ||
                 std::fabs(camGate.filmRect[3] - camGate.resRect[3]) > 2e-3f);
            if (camGate.drawFilmGate && (!camGate.drawMask || (camGate.drawResGate && filmDiffersRes))) {
                pushRectLines2D(camGate.filmRect[0], camGate.filmRect[2], camGate.filmRect[1], camGate.filmRect[3]);
            }
            if (camGate.drawResGate && !camGate.drawMask) {
                pushRectLines2D(camGate.resRect[0], camGate.resRect[2], camGate.resRect[1], camGate.resRect[3]);
            }
            const float cx = 0.5f * (camGate.activeRect[0] + camGate.activeRect[1]);
            const float cy = 0.5f * (camGate.activeRect[2] + camGate.activeRect[3]);
            const float hx = 0.5f * (camGate.activeRect[1] - camGate.activeRect[0]);
            const float hy = 0.5f * (camGate.activeRect[3] - camGate.activeRect[2]);
            if (camGate.drawSafeAction) {
                pushRectLines2D(cx - hx * 0.90f, cy - hy * 0.90f, cx + hx * 0.90f, cy + hy * 0.90f);
            }
            if (camGate.drawSafeTitle) {
                pushRectLines2D(cx - hx * 0.80f, cy - hy * 0.80f, cx + hx * 0.80f, cy + hy * 0.80f);
            }
            GLsizei linesCount = static_cast<GLsizei>(gateVerts.size() / 3u) - linesFirst;

            if (!gateVerts.empty()) {
                gGl.bufferData(GL_ARRAY_BUFFER, static_cast<GLsizeiptrRP>(gateVerts.size() * sizeof(float)), gateVerts.data(), GL_DYNAMIC_DRAW);
                gGl.enableVertexAttribArray(0);
                gGl.vertexAttribPointer(0, 3, GL_FLOAT, GL_FALSE, 3 * sizeof(float), nullptr);
                if (maskCount > 0) {
                    gGl.uniform4f(locCol, camGate.maskColor[0], camGate.maskColor[1], camGate.maskColor[2], camGate.maskColor[3]);
                    glDrawArrays(GL_TRIANGLES, maskFirst, maskCount);
                }
                if (linesCount > 0) {
                    gGl.uniform4f(locCol, 0.58f, 0.62f, 0.66f, 0.82f);
                    glDrawArrays(GL_LINES, linesFirst, linesCount);
                }
            }
        }

        gGl.bindVertexArray(static_cast<GLuint>(prevVao));
        gGl.bindBuffer(GL_ARRAY_BUFFER, static_cast<GLuint>(prevVbo));
        gGl.useProgram(static_cast<GLuint>(prevProg));
        glViewport(prevViewport[0], prevViewport[1], prevViewport[2], prevViewport[3]);
        if (prevScissor) glEnable(GL_SCISSOR_TEST);
        gGl.blendFuncSeparate(
            static_cast<GLenum>(prevSrcRgb), static_cast<GLenum>(prevDstRgb),
            static_cast<GLenum>(prevSrcAlpha), static_cast<GLenum>(prevDstAlpha)
        );
        if (prevBlend) glEnable(GL_BLEND); else glDisable(GL_BLEND);
        if (prevDepth) glEnable(GL_DEPTH_TEST); else glDisable(GL_DEPTH_TEST);
        if (prevCull) glEnable(GL_CULL_FACE); else glDisable(GL_CULL_FACE);
        glDepthFunc(static_cast<GLenum>(prevDepthFunc));
        glDepthMask(prevDepthMask);

        gFrameProf.ovPassMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tStart).count();
        return MS::kSuccess;
    }
};

static std::string gLastOpTimings;

class PreviewToonOverride : public MRenderOverride {
    ShadowDepthPass shadowPasses[kMaxShadowSlots]{
        ShadowDepthPass(0), ShadowDepthPass(1), ShadowDepthPass(2), ShadowDepthPass(3)
    };
    SkyVisDepthPass skyVisPasses[kSkyVisTiles]{
        SkyVisDepthPass(0),  SkyVisDepthPass(1),  SkyVisDepthPass(2),  SkyVisDepthPass(3),
        SkyVisDepthPass(4),  SkyVisDepthPass(5),  SkyVisDepthPass(6),  SkyVisDepthPass(7),
        SkyVisDepthPass(8),  SkyVisDepthPass(9),  SkyVisDepthPass(10), SkyVisDepthPass(11),
        SkyVisDepthPass(12), SkyVisDepthPass(13), SkyVisDepthPass(14), SkyVisDepthPass(15)
    };
    StandardScenePass stdScene{"ReaPencil_scene", false, false};
    StandardScenePass stdDefaultMatScene{"ReaPencil_scene_default_mat", false, true};
    StandardScenePass alphaSurface{"ReaPencil_alpha_surface", true, false};
    QuadDrawBgPass quadDrawBg;
    QuadDrawActivePass quadDrawActive;
    DefaultMaterialPass defaultMatPass;
    BaseNonToonPass toonBase;
    ClearBackgroundPass clearBgPass;
    RtxCompositePass rtxComposite;
    RtxVolFogPass rtxVolFog;
    CameraDofPass cameraDof;
    PostProcessPass postProcess;
    FullViewportFgPass fullViewportFg;
    ToonSinglePass toonSingle;
    MultiShaderToonPass multiShaderOpaque{"ReaPencil_toon_multi_opaque", false};
    ToonTransparentPass toonTransparent;
    MultiShaderToonPass multiShaderTransparent{"ReaPencil_toon_multi_transparent", true};
    std::vector<std::unique_ptr<ToonMultiPass>> toonMultiPasses;
    AlphaDepthPass alphaDepth;
    PencilLinesPass pencilLines;
    ImagePlanePass imagePlanePass;
    OverlayPass overlay;
    RtxFastOverlayPass fastOverlay;
    RtxSelectionWirePass rtxSelectionWire;
    MHUDRender hud;
    MPresentTarget present{"ReaPencil_present"};

    std::vector<MRenderOperation*> ops;
    size_t cursor = 0;
    std::chrono::steady_clock::time_point opStart;
    std::string opTimingsBuf;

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
        opTimingsBuf.clear();
        opStart = std::chrono::steady_clock::now();
        return !ops.empty();
    }
    MRenderOperation* renderOperation() override {
        return cursor < ops.size() ? ops[cursor] : nullptr;
    }
    bool nextRenderOperation() override {
        auto now = std::chrono::steady_clock::now();
        if (cursor < ops.size() && ops[cursor]) {
            double dt = std::chrono::duration<double, std::milli>(now - opStart).count();
            if (!opTimingsBuf.empty()) opTimingsBuf += ' ';
            char b[96];
            std::snprintf(b, sizeof(b), "%s=%.1f", ops[cursor]->name().asChar(), dt);
            opTimingsBuf += b;
        }
        opStart = now;
        ++cursor;
        return cursor < ops.size();
    }

    MStatus cleanup() override {
        gGlInterop.flushPendingSignal();
        auto now = std::chrono::steady_clock::now();
        gFrameProf.overrideTotalMs = std::chrono::duration<double, std::milli>(now - gFrameProf.frameStart).count();
        gLastOpTimings = opTimingsBuf;
        if (gRtxCurrentFrameIsRealPlayback) {
            gRtxCurrentFrameIsRealPlayback = false;
            const double renderMs = gFrameProf.overrideTotalMs;
            if (renderMs > 1.0 && renderMs < 2000.0) {
                gRtxPlaybackRealRenderMs = (gRtxPlaybackRealRenderMs <= 1e-3)
                    ? renderMs
                    : (gRtxPlaybackRealRenderMs * 0.75 + renderMs * 0.25);
            }
        }
        if (isPlaybackActive() && gRtxFgBurst.hasPending()) {
            const size_t remFrames = gRtxFgBurst.frames.size() - gRtxFgBurst.nextIndex;
            if (gRtxFgBurst.hasBurstDeadline && remFrames > 0) {
                const double remMs = std::chrono::duration<double, std::milli>(gRtxFgBurst.burstDeadline - now).count();
                if (remMs >= static_cast<double>(remFrames) * 2.0) {
                    const double stepMs = std::clamp(
                        std::min(gRtxFgBurst.subIntervalMs, remMs / static_cast<double>(remFrames)),
                        2.0, 35.0);
                    gRtxFgBurst.subIntervalMs = stepMs;
                    gRtxFgBurst.nextPresentTime = now + std::chrono::microseconds(static_cast<int64_t>(stepMs * 1000.0));
                    gRtxFgBurst.hasNextPresentTime = true;
                } else {
                    gRtxFgBurst.subIntervalMs = 0.0;
                    gRtxFgBurst.hasNextPresentTime = false;
                }
            } else if (gRtxFgBurst.subIntervalMs >= 1.5) {
                const auto delayUs = static_cast<int64_t>(std::clamp(gRtxFgBurst.subIntervalMs, 1.5, 35.0) * 1000.0);
                gRtxFgBurst.nextPresentTime = now + std::chrono::microseconds(delayUs);
                gRtxFgBurst.hasNextPresentTime = true;
            } else {
                gRtxFgBurst.hasNextPresentTime = false;
            }
        } else {
            gRtxFgBurst.hasNextPresentTime = false;
        }
        if (auto fn = resolveOverridePanel()) fn("");
        if (auto fnA = resolveAlphaPhase()) fnA(0);
        gPencilLinesDrawnThisFrame = false;
        return MS::kSuccess;
    }

    MStatus setup(const MString& destination) override {
        auto tSetupStart = std::chrono::steady_clock::now();
        gFrameProf = FrameProfileStats{};
        gFrameProf.frameStart = tSetupStart;
        ++gFrameCounter;

        auto frameCtx = getFrameContext();
        M3dView resolvedView;
        MString panelDest = destination;
        bool resolvedIsModelPanel = false;
        const bool hasResolvedView = resolveM3dViewForDestination(
            destination, frameCtx, resolvedView, panelDest, resolvedIsModelPanel);
        const std::string panelStr(panelDest.asChar());
        if (resolvedIsModelPanel && !panelStr.empty()) {
            watchPanelOverride(panelStr);
        }

        // Resolve active panel Isolate Select state once at the top of setup() so ALL modes
        // (Use All Lights OFF, DLSS-FG fast sub-frame, RTX, aiToon, and ReaPencil Line Preview)
        // immediately observe Isolate Select toggles, member edits, and empty isolate sets.
        gFrameIsoActive = false;
        gFrameIsoKeys.clear();
        if (hasResolvedView && resolvedView.viewIsFiltered()) {
            gFrameIsoActive = true;
            MSelectionList isoLst;
            if (resolvedView.filteredObjectList(isoLst)) {
                buildIsoKeySet(isoLst, gFrameIsoKeys);
            }
        }
        const uint64_t curFrameIsoHash = computeIsoKeyHash(gFrameIsoActive, gFrameIsoKeys);
        if (gFrameIsoActive != gPrevLinesIsoActive || curFrameIsoHash != gPrevLinesIsoHash || panelStr != gPrevLinesIsoPanel) {
            gPrevLinesIsoActive = gFrameIsoActive;
            gPrevLinesIsoHash = curFrameIsoHash;
            gPrevLinesIsoPanel = panelStr;
            if (auto fnDirty = resolveRetainedSetDirty()) fnDirty(1);
            if (gRtxFgBurst.hasPending()) clearFgPlaybackState();
        }

        // ReaPencil Preview <-> Use All Lights UX:
        //   - Switching a panel into ReaPencil Preview automatically enables "Use All Lights" (displayLights="all").
        //   - Turning "Use All Lights" OFF while staying in ReaPencil Preview outputs pure native Viewport 2.0
        //     (skipping Python sync, DXR/aiToon rendering, and ReaPencil outlines) while keeping GPU caches hot.
        bool lightingIsAll = true;
        if (frameCtx) {
            lightingIsAll = (frameCtx->getLightingMode() == MFrameContext::kSceneLights);
        } else if (!panelStr.empty()) {
            M3dView view;
            M3dView::LightingMode lm = M3dView::kLightDefault;
            if (M3dView::getM3dViewFromModelPanel(panelDest, view) && view.getLightingMode(lm)) {
                lightingIsAll = (lm == M3dView::kLightAll);
            }
        }
        bool pendingAutoLit = false;
        if (resolvedIsModelPanel && !panelStr.empty()) {
            if (gAutoLitPanels.find(panelStr) == gAutoLitPanels.end()) {
                gAutoLitPanels.insert(panelStr);
                if (!lightingIsAll) {
                    gAutoLitPendingPanels[panelStr] = tSetupStart;
                    scheduleAutoUseAllLights(panelStr);
                    pendingAutoLit = true;
                }
            } else {
                auto itPend = gAutoLitPendingPanels.find(panelStr);
                if (itPend != gAutoLitPendingPanels.end()) {
                    if (lightingIsAll) {
                        gAutoLitPendingPanels.erase(itPend);
                    } else {
                        double elapsedMs = std::chrono::duration<double, std::milli>(tSetupStart - itPend->second).count();
                        if (elapsedMs < 1500.0) {
                            pendingAutoLit = true;
                        } else {
                            gAutoLitPendingPanels.erase(itPend);
                        }
                    }
                }
            }
        }
        MString rawCtxDest = destination;
        if (frameCtx) {
            MString d;
            if (frameCtx->renderingDestination(d) == MFrameContext::k3dViewport && d.length() > 0) {
                rawCtxDest = d;
            }
        }
        if (!(lightingIsAll || pendingAutoLit)) {
            if (resolvedIsModelPanel && !panelStr.empty()) {
                gSuspendedReaPencilPanels.insert(panelStr);
            }
            // Keep ReaPencil Line Preview outlines visible on top of fast native VP2 shading (stdScene),
            // while skipping RTX/aiToon/PostProcess passes and keeping Renderer on "ReaPencil Preview"!
            if (auto fn = resolveOverridePanel()) fn(rawCtxDest.asChar());
            gRtxActiveThisFrame = false;
            if (gRtxFgBurst.hasPending()) {
                clearFgPlaybackState();
            }
            ops.clear();
            applyBackgroundClear(stdScene);
            ops.push_back(&stdScene);
            ops.push_back(&hud);
            ops.push_back(&present);
            return MS::kSuccess;
        }
        if (resolvedIsModelPanel && !panelStr.empty()) {
            gSuspendedReaPencilPanels.erase(panelStr);
        }

        if (auto fn = resolveOverridePanel()) fn(rawCtxDest.asChar());

        // Zero-Python fast path on clean interactive frames!
        if (gPythonNeedsSetup) {
            MString pyCmd = MString("import reatoon.toon_viewport as _tv; _tv.on_setup('") + panelDest + "')";
            MGlobal::executePythonCommand(pyCmd, false, false);
            if (pendingAutoLit && resolvedIsModelPanel && !panelStr.empty()) {
                gAutoLitPendingPanels[panelStr] = std::chrono::steady_clock::now();
            }
        }

        ops.clear();
        for (int s = 0; s < kMaxShadowSlots; ++s) {
            gShadowSlots[s].readyThisFrame = false;
        }
        gSkyVisReadyThisFrame = false;
        gHasMainCam = false;
        gHasMainEye = false;
        gRtxCamBasisValid = false;
        gRtxSetupCamWorldValid = false;
        if (gQuadDrawOverrideMode < 0) {
            refreshQuadDrawState();
        }
        unsigned int dispStyle = 0;
        bool inInteraction = false;
        bool inSelection = false;
        if (auto ctx = getFrameContext()) {
            dispStyle = ctx->getDisplayStyle();
            inInteraction = ctx->inUserInteraction();
            inSelection = (ctx->getSelectionInfo() != nullptr);
            {
                MFrameContext::BackgroundParams bg;
                ctx->getBackgroundParameters(bg);
                gRtxBgC1[0] = bg.clearColor1.r; gRtxBgC1[1] = bg.clearColor1.g; gRtxBgC1[2] = bg.clearColor1.b;
                gRtxBgC2[0] = bg.clearColor2.r; gRtxBgC2[1] = bg.clearColor2.g; gRtxBgC2[2] = bg.clearColor2.b;
                gRtxBgGradient = bg.displayGradient;
            }
            MDagPath camPath = ctx->getCurrentCameraPath();
            if (camPath.isValid()) {
                gMainCam = MCameraOverride();
                gMainCam.mCameraPath = camPath;
                gHasMainCam = true;

                MStatus camStatus;
                MFnCamera fnCam(camPath, &camStatus);
                MMatrix camWorld = camPath.inclusiveMatrix(&camStatus);
                if (camStatus) {
                    for (int r = 0; r < 4; ++r) {
                        for (int c = 0; c < 4; ++c) {
                            gRtxSetupCamWorld[r * 4 + c] = camWorld(r, c);
                        }
                    }
                    gRtxSetupCamWorldValid = true;

                    auto normVec = [](double x, double y, double z, float out[3], float fx, float fy, float fz) {
                        double len = std::sqrt(x * x + y * y + z * z);
                        if (len > 1e-8) {
                            out[0] = static_cast<float>(x / len);
                            out[1] = static_cast<float>(y / len);
                            out[2] = static_cast<float>(z / len);
                        } else {
                            out[0] = fx; out[1] = fy; out[2] = fz;
                        }
                    };
                    normVec(camWorld(0, 0), camWorld(0, 1), camWorld(0, 2), gRtxCamRight, 1.0f, 0.0f, 0.0f);
                    normVec(camWorld(1, 0), camWorld(1, 1), camWorld(1, 2), gRtxCamUp, 0.0f, 1.0f, 0.0f);
                    normVec(-camWorld(2, 0), -camWorld(2, 1), -camWorld(2, 2), gRtxCamFwd, 0.0f, 0.0f, -1.0f);
                    MStatus cSt;
                    double nClip = fnCam.nearClippingPlane(&cSt);
                    gRtxCamNear = (cSt && nClip > 1e-5) ? static_cast<float>(nClip) : 0.1f;
                    double fClip = fnCam.farClippingPlane(&cSt);
                    gRtxCamFar = (cSt && fClip > nClip) ? static_cast<float>(fClip) : 10000.0f;
                    double vFov = fnCam.verticalFieldOfView(&cSt);
                    gRtxCamFovY = (cSt && vFov > 0.01 && vFov < 3.1) ? static_cast<float>(vFov) : 0.6f;

                    bool isOrtho = fnCam.isOrtho(&camStatus);
                    gRtxCamIsOrtho = (camStatus && isOrtho);
                    gRtxCamBasisValid = true;

                    // Extract active Camera Depth of Field parameters (Arnold aiEnableDOF priority, fallback Maya native depthOfField)
                    gFrameDof = CameraDofState();
                    if (gDofSettingEnabled && !gRtxCamIsOrtho) {
                        const double camWorldScale = std::sqrt(
                            camWorld(2, 0) * camWorld(2, 0) +
                            camWorld(2, 1) * camWorld(2, 1) +
                            camWorld(2, 2) * camWorld(2, 2)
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
                            MFnDependencyNode fnCamNode(camPath.node(), &dnSt);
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
                            gFrameDof.enabled = true;
                            gFrameDof.focusDist = std::max(aiFocus * ws, gRtxCamNear * 1.05f);
                            gFrameDof.apertureRadius = aiAperSize * ws;
                        } else {
                            MStatus dSt;
                            bool mayaDofOn = fnCam.isDepthOfField(&dSt) && dSt;
                            if (mayaDofOn) {
                                double fd = fnCam.focusDistance(&dSt);
                                double fstop = fnCam.fStop(&dSt);
                                double flMm = fnCam.focalLength(&dSt);
                                double camSc = fnCam.cameraScale(&dSt);
                                double frScale = 1.0;
                                {
                                    MStatus dnSt2, pSt2;
                                    MFnDependencyNode fnCamNode2(camPath.node(), &dnSt2);
                                    if (dnSt2) {
                                        MPlug pFrs = fnCamNode2.findPlug("focusRegionScale", true, &pSt2);
                                        if (pSt2) frScale = pFrs.asDouble();
                                    }
                                }
                                // Maya focalLength is in mm -> internal cm = flMm * 0.1; entrance pupil radius = 0.5 * f / fStop
                                double flCm = std::max(flMm, 0.1) * 0.1 * std::max(camSc, 1e-4);
                                double aperR = (0.5 * flCm) / (std::max(fstop, 0.05) * std::max(frScale, 1e-4));
                                if (aperR > 1e-5 && fd > 1e-4) {
                                    gFrameDof.enabled = true;
                                    gFrameDof.focusDist = std::max(static_cast<float>(fd) * ws, gRtxCamNear * 1.05f);
                                    gFrameDof.apertureRadius = static_cast<float>(aperR) * ws;
                                }
                            }
                        }
                        if (gFrameDof.enabled) {
                            gFrameDof.blades = static_cast<uint32_t>(std::clamp(aiBlades, 0, 40));
                            gFrameDof.rotationRad = aiRotDeg * (3.14159265359f / 180.0f);
                            gFrameDof.curvature = std::clamp(aiCurv, -20.0f, 20.0f);
                            gFrameDof.aspectRatio = std::clamp(aiAspect, 0.1f, 10.0f);
                        }
                    }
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
        gWireOnShadedThisFrame = ((dispStyle & MFrameContext::kWireFrame) != 0);
        gHasSelectedMeshComponents = false;
        bool hasActiveSelection = false;
        MSelectionList compSelMeshes;
        {
            auto addMeshAndShapes = [&](const MDagPath& dp) {
                if (!dp.isValid()) return;
                compSelMeshes.add(dp, MObject::kNullObj, true);
                if (!dp.node().hasFn(MFn::kMesh)) {
                    MStatus ditSt;
                    MItDag itSub(MItDag::kDepthFirst, MFn::kMesh, &ditSt);
                    if (ditSt && itSub.reset(dp, MItDag::kDepthFirst, MFn::kMesh)) {
                        for (; !itSub.isDone(); itSub.next()) {
                            MDagPath mp;
                            if (itSub.getPath(mp) && mp.isValid()) {
                                MStatus mst;
                                MFnDagNode fnD(mp, &mst);
                                if (mst && !fnD.isIntermediateObject()) {
                                    compSelMeshes.add(mp, MObject::kNullObj, true);
                                }
                            }
                        }
                    }
                }
            };

            // 1) Active component selections (or active object selections while in a modeling/cut tool)
            MSelectionList selCheck;
            if (MGlobal::getActiveSelectionList(selCheck) && selCheck.length() > 0) {
                hasActiveSelection = true;
                for (unsigned si = 0; si < selCheck.length(); ++si) {
                    MDagPath sp;
                    MObject comp;
                    if (selCheck.getDagPath(si, sp, comp) && sp.isValid()) {
                        if (!comp.isNull() || gModelingToolActive) {
                            gHasSelectedMeshComponents = true;
                            addMeshAndShapes(sp);
                        }
                    }
                }
            }

            // 2) Hilite list: meshes in Component Edit Mode (Vertex/Edge/Face/Multi/Multi-Cut)
            //    even when ZERO vertices/edges/faces are currently selected!
            MSelectionList hiliteCheck;
            if (MGlobal::getHiliteList(hiliteCheck) && hiliteCheck.length() > 0) {
                hasActiveSelection = true;
                for (unsigned hi = 0; hi < hiliteCheck.length(); ++hi) {
                    MDagPath hp;
                    if (hiliteCheck.getDagPath(hi, hp) && hp.isValid()) {
                        gHasSelectedMeshComponents = true;
                        addMeshAndShapes(hp);
                    }
                }
            }
        }
        gUseOverlayObjectSet = false;
        gOverlayUseDirectCache = false;
        if (inSelection) {
            applyBackgroundClear(stdScene);
            ops.push_back(&stdScene);
            ops.push_back(&hud);
            ops.push_back(&present);
            return MS::kSuccess;
        }

        bool wireframeOnly = ((dispStyle & MFrameContext::kWireFrame) != 0) &&
            ((dispStyle & (MFrameContext::kGouraudShaded | MFrameContext::kFlatShaded)) == 0);
        if (wireframeOnly) {
            gRtxActiveThisFrame = false;
            applyBackgroundClear(stdScene);
            ops.push_back(&stdScene);
            ops.push_back(&hud);
            ops.push_back(&present);
            return MS::kSuccess;
        }

        bool quadDrawNow = (gQuadDrawOverrideMode >= 0) ? (gQuadDrawOverrideMode != 0) : gQuadDrawActive;
        if (quadDrawNow) {
            // Single native VP2 MSceneRender with kDefaultMaterial:
            // - Renders all live/background meshes (aiToon, aiStandardSurface, layeredTexture lambert)
            //   in Maya's native default gray (zero glare, zero modelingToolkit shaderOverride conflict!)
            // - Preserves image planes, active Quad Draw blue mesh, black wireframe, and green/yellow dots!
            gRtxActiveThisFrame = false;
            stdDefaultMatScene.cachedDispStyle = dispStyle;
            applyBackgroundClear(stdDefaultMatScene);
            ops.push_back(&stdDefaultMatScene);
            ops.push_back(&hud);
            ops.push_back(&present);
            return MS::kSuccess;
        }

        bool useDefaultMat = false;
        if (gDefaultMatOverrideMode >= 0) {
            useDefaultMat = (gDefaultMatOverrideMode != 0);
        } else {
            M3dView view;
            if (panelDest.length() > 0 && M3dView::getM3dViewFromModelPanel(panelDest, view)) {
                useDefaultMat = view.usingDefaultMaterial();
            } else {
                useDefaultMat = ((dispStyle & MFrameContext::kDefaultMaterial) != 0);
            }
        }
        if (useDefaultMat) {
            gRtxActiveThisFrame = false;
            stdDefaultMatScene.cachedDispStyle = dispStyle;
            applyBackgroundClear(stdDefaultMatScene);
            ops.push_back(&stdDefaultMatScene);
            ops.push_back(&hud);
            ops.push_back(&present);
            return MS::kSuccess;
        }

        // Histories and deferred images can only be reused by the same view.
        const MDagPath currentCamera = gHasMainCam ? gMainCam.mCameraPath : MDagPath();
        const bool ortho = gRtxCamBasisValid && gRtxCamIsOrtho;
        if (!gCameraViewId || gTemporalPanel != panelStr || !(gTemporalCamera == currentCamera) || gTemporalOrtho != ortho) {
            gRtxAsync.waitIdle();
            gRtxAsync.discardCompleted();
            gRtxGlValid = false;
            clearFgPlaybackState();
            ++gCameraViewId;
            gTemporalPanel = panelStr;
            gTemporalCamera = currentCamera;
            gTemporalOrtho = ortho;
        }
        // Ultra-fast DLSS Frame Generation paced sub-frame presentation (~0.3-1.0ms):
        // Skips Maya scene/light/BVH sync & DX12 raytracing (and skips VP2 toon passes in full-viewport mode!)
        gRtxFgPresentingSubFrame = false;
        gUseFullViewportFgThisFrame = false;
        const bool isPlayingNow = isPlaybackActive();
        const double curSetupTimeVal = MAnimControl::currentTime().value();
        gSetupTimeChangedThisFrame = (std::fabs(curSetupTimeVal - gLastSetupTimelineVal) > 1e-6);
        gLastSetupTimelineVal = curSetupTimeVal;
        const bool isInteractiveSetup = (gRtxForceInteractionMode >= 0)
            ? (gRtxForceInteractionMode != 0)
            : (MGlobal::mayaState() == MGlobal::kInteractive);
        {
            const double curTimelineVal = curSetupTimeVal;
            const uint64_t setupSceneGen = (static_cast<uint64_t>(gBucketRevision) << 32)
                                         ^ (static_cast<uint64_t>(gSceneGeomGeneration) << 16)
                                         ^ static_cast<uint64_t>(gMaterialRevision)
                                         ^ curFrameIsoHash;
            gSetupSceneGenThisFrame = setupSceneGen;
            gSetupPanelNameThisFrame = panelStr;
            if (!isPlayingNow && (gRtxFgBurst.hasPending() || gRtxPrevFramePlaying)) {
                clearFgPlaybackState();
            }
            bool canFastFgSubFrame = false;
            int setupVpOx = 0, setupVpOy = 0, setupVpW = 0, setupVpH = 0;
            bool hasSetupVpDim = false;
            if (frameCtx) {
                frameCtx->getViewportDimensions(setupVpOx, setupVpOy, setupVpW, setupVpH);
                hasSetupVpDim = (setupVpW > 0 && setupVpH > 0);
            }
            const bool vpDimMatchesBurst = (!hasSetupVpDim) ||
                (gRtxFgBurst.displayW == static_cast<uint32_t>(setupVpW) &&
                 gRtxFgBurst.displayH == static_cast<uint32_t>(setupVpH));
            const bool panelMatchesBurst = gRtxFgBurst.panelName.empty() || gRtxFgBurst.panelName == panelStr;
            if (isPlayingNow && (gRtxFgBurst.isFullViewport || gRtxEnabled) && gRtxEngine.isAvailable() && gRtxFgBurst.hasPending() &&
                vpDimMatchesBurst && panelMatchesBurst &&
                gRtxFgBurst.sceneGen == setupSceneGen &&
                std::fabs(curTimelineVal - gRtxFgBurst.timelineTime) < 1e-4 &&
                gRtxSetupCamWorldValid && gRtxFgBurst.camWorldValid) {
                bool camSame = true;
                for (int ci = 0; ci < 16; ++ci) {
                    if (std::fabs(gRtxSetupCamWorld[ci] - gRtxFgBurst.camWorld[ci]) > 1e-4) {
                        camSame = false;
                        break;
                    }
                }
                if (camSame) canFastFgSubFrame = true;
            }
            if (canFastFgSubFrame) {
                gRtxFgPresentingSubFrame = true;
                ++gRtxFgPresentedSubFrames;
                if (gRtxFgBurst.isFullViewport) {
                    // Full-viewport (aiToon / hybrid RTX+aiToon) fast sub-frame:
                    // draws pre-composited interpolated color + depth in <1ms without re-running VP2 toon or RTX!
                    gRtxActiveThisFrame = gRtxFgBurst.rtxOwnsAll;
                    ops.push_back(&fullViewportFg);
                    if (gHasOverlayImagePlanes) ops.push_back(&imagePlanePass);
                    if (gRtxActiveThisFrame && hasActiveSelection) ops.push_back(&rtxSelectionWire);
                    if (gRtxActiveThisFrame && !gWireOnShadedThisFrame && gRtxSelectionHighlight && !(gModelingToolActive && !gHasSelectedMeshComponents)) {
                        gUseOverlayObjectSet = true;
                        gOverlayUseDirectCache = (!gFrameIsoActive && !gHasSelectedMeshComponents);
                    }
                    const MUint64 vpExclSub = frameCtx ? frameCtx->objectTypeExclusions() : 0ull;
                    const bool ovTypesHiddenSub = frameCtx && !hasActiveSelection && !gOverlayHasUnexcludableItem &&
                        ((vpExclSub & MFrameContext::kExcludeGrid) != 0ull) &&
                        ((gOverlayNonMeshTypeMask & ~vpExclSub) == 0ull);
                    const bool skipEmptyOv = !activeCameraHasGateDisplay() && gUseOverlayObjectSet && !gHasSelectedMeshComponents &&
                        (((gOverlayUseDirectCache ? gOverlayNonMeshCache.length() : gOverlayFrameSet.length()) == 0u) || ovTypesHiddenSub);
                    if (!skipEmptyOv) {
                        const bool useFastOvSub = gRtxActiveThisFrame && gUseOverlayObjectSet && !gHasSelectedMeshComponents &&
                            !gWireOnShadedThisFrame && !gOverlayHasUnexcludableItem;
                        ops.push_back(useFastOvSub ? static_cast<MRenderOperation*>(&fastOverlay) : static_cast<MRenderOperation*>(&overlay));
                    }
                    ops.push_back(&hud);
                    ops.push_back(&present);
                    gFrameProf.setupTotalMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tSetupStart).count();
                    return MS::kSuccess;
                }
                gRtxActiveThisFrame = true;
                if (gHasNonToonObjects && !gRtxHandlesAiToon) {
                    applyBackgroundClear(toonBase);
                    ops.push_back(&toonBase);
                } else {
                    clearBgPass.c1[0] = gRtxBgC1[0]; clearBgPass.c1[1] = gRtxBgC1[1]; clearBgPass.c1[2] = gRtxBgC1[2]; clearBgPass.c1[3] = 1.0f;
                    clearBgPass.c2[0] = gRtxBgC2[0]; clearBgPass.c2[1] = gRtxBgC2[1]; clearBgPass.c2[2] = gRtxBgC2[2]; clearBgPass.c2[3] = 1.0f;
                    clearBgPass.gradient = gRtxBgGradient;
                    ops.push_back(&clearBgPass);
                }
                ops.push_back(&rtxComposite);
                if (gHasAiToonBuckets && gToonEnabled && !gActiveBuckets.empty() && !gRtxHandlesAiToon) {
                    if (!gForceMultiPass) {
                        if (gHasAiToonOpaque) ops.push_back(&toonSingle);
                        if (gHasAiToonMultiOpaque) ops.push_back(&multiShaderOpaque);
                        if (gHasAiToonTransparent) ops.push_back(&toonTransparent);
                        if (gHasAiToonMultiTransparent) ops.push_back(&multiShaderTransparent);
                    } else {
                        for (size_t i = 0; i < gActiveBuckets.size() && i < toonMultiPasses.size(); ++i) {
                            toonMultiPasses[i]->bucketIndex = i;
                            ops.push_back(toonMultiPasses[i].get());
                        }
                    }
                }
                if (gAlphaMode) ops.push_back(&alphaDepth);
                if (gLinesBeforeEffects && refreshPencilLineHelpersCache()) {
                    gPencilLinesDrawnThisFrame = true;
                    ops.push_back(&pencilLines);
                }
                if (gVolFogResolved.mode != 0u || gRtxEngine.hasVolumeMesh()) ops.push_back(&rtxVolFog);
                if (gHasOverlayImagePlanes) ops.push_back(&imagePlanePass);
                if (hasActiveSelection) ops.push_back(&rtxSelectionWire);
                if (!gWireOnShadedThisFrame && gRtxSelectionHighlight && !(gModelingToolActive && !gHasSelectedMeshComponents)) {
                    gUseOverlayObjectSet = true;
                    gOverlayUseDirectCache = (!gFrameIsoActive && !gHasSelectedMeshComponents);
                }
                const MUint64 vpExclSub2 = frameCtx ? frameCtx->objectTypeExclusions() : 0ull;
                const bool ovTypesHiddenSub2 = frameCtx && !hasActiveSelection && !gOverlayHasUnexcludableItem &&
                    ((vpExclSub2 & MFrameContext::kExcludeGrid) != 0ull) &&
                    ((gOverlayNonMeshTypeMask & ~vpExclSub2) == 0ull);
                const bool skipEmptyOv = !activeCameraHasGateDisplay() && gUseOverlayObjectSet && !gHasSelectedMeshComponents &&
                    (((gOverlayUseDirectCache ? gOverlayNonMeshCache.length() : gOverlayFrameSet.length()) == 0u) || ovTypesHiddenSub2);
                if (!skipEmptyOv) {
                    const bool useFastOvSub2 = gUseOverlayObjectSet && !gHasSelectedMeshComponents &&
                        !gWireOnShadedThisFrame && !gOverlayHasUnexcludableItem;
                    ops.push_back(useFastOvSub2 ? static_cast<MRenderOperation*>(&fastOverlay) : static_cast<MRenderOperation*>(&overlay));
                }
                ops.push_back(&hud);
                ops.push_back(&present);
                gFrameProf.setupTotalMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tSetupStart).count();
                return MS::kSuccess;
            }
            if (gRtxFgBurst.hasPending()) {
                gRtxFgDroppedSubFrames += static_cast<uint32_t>(gRtxFgBurst.frames.size() - gRtxFgBurst.nextIndex);
                gGlInterop.flushFgHoldSignal();
                gRtxFgBurst.clear();
            }
        }

        gPencilLinesDrawnThisFrame = false;
        const bool drawLinesBeforeFx = gLinesBeforeEffects && refreshPencilLineHelpersCache();
        resolveActiveVolFogParams(gVolFogResolved);
        const bool volFogActive = (gVolFogResolved.mode != 0u);
        bool hasProxyOrInstancer = !gRtxActiveProxyNodes.empty() || hasAnyVisibleInstancer();
        bool useToon = gToonEnabled && !gShaderPath.empty() && !gPendingBuckets.empty();
        if (useToon) {
            auto tLightStart = std::chrono::steady_clock::now();
            updateDirectionalLights();
            useToon = syncBucketsToGpu() && !gActiveBuckets.empty();
            if (useToon && (gHasPbrBuckets || (gHasAiToonBuckets && gRtxHandlesAiToon) || hasProxyOrInstancer || volFogActive)) {
                updatePbrLightsAndSky();
            }
            gFrameProf.lightsMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tLightStart).count();
        }

        gRtxActiveThisFrame = false;
        gUseRaytracedDofThisFrame = false;
        gUsePostDofThisFrame = false;
        if (useToon) {
            if (gFrameIsoActive) {
                filterSelectionListByIso(gNonToonObjects, gIsoNonToonObjects, gFrameIsoKeys);
                filterSelectionListByIso(gActiveToonObjects, gIsoToonObjects, gFrameIsoKeys);
                filterSelectionListByIso(gActiveOpaqueToonObjects, gIsoOpaqueToonObjects, gFrameIsoKeys);
                filterSelectionListByIso(gActiveTransparentToonObjects, gIsoTransparentToonObjects, gFrameIsoKeys);
                filterSelectionListByIso(gActiveAiToonAllObjects, gIsoAiToonAllObjects, gFrameIsoKeys);
                filterSelectionListByIso(gActiveAiToonOpaqueObjects, gIsoAiToonOpaqueObjects, gFrameIsoKeys);
                filterSelectionListByIso(gActiveAiToonTransparentObjects, gIsoAiToonTransparentObjects, gFrameIsoKeys);
                filterSelectionListByIso(gShadowCasterObjects, gIsoShadowCasterObjects, gFrameIsoKeys);
                if (gForceMultiPass) {
                    gIsoBucketSelections.resize(gActiveBuckets.size());
                    for (size_t i = 0; i < gActiveBuckets.size(); ++i) {
                        filterSelectionListByIso(gActiveBuckets[i]->selection, gIsoBucketSelections[i], gFrameIsoKeys);
                    }
                }
            }
            if ((gHasPbrBuckets || (gHasAiToonBuckets && gRtxHandlesAiToon) || hasProxyOrInstancer || volFogActive) && gRtxEnabled) {
                gRtxActiveThisFrame = syncRtxSceneFromMaya(panelDest, gFrameIsoActive, gFrameIsoKeys);
            }
            // Decide physical Ray-Traced Thin-Lens DOF vs GPU Bokeh Post-DOF:
            //   - Stationary pure RTX PBR scenes -> true physical thin-lens ray-traced DOF in DXR!
            //   - Interactive orbit / playback / aiToon / Hybrid / VolFog / Alpha -> noise-free GPU Bokeh CameraDofPass!
            if (gFrameDof.enabled && !gRtxCamIsOrtho) {
                bool camMovedDof = false;
                if (gRtxSetupCamWorldValid) {
                    if (gDofHasPrevCamWorld) {
                        for (int ci = 0; ci < 16; ++ci) {
                            if (std::fabs(gRtxSetupCamWorld[ci] - gDofPrevCamWorld[ci]) > 1e-5) {
                                camMovedDof = true;
                                break;
                            }
                        }
                    }
                    std::memcpy(gDofPrevCamWorld, gRtxSetupCamWorld, sizeof(gDofPrevCamWorld));
                    gDofHasPrevCamWorld = true;
                }
                const bool forceInter = (gRtxForceInteractionMode > 0);
                // NOTE: Do NOT include bare `inInteraction` (MFrameContext::inUserInteraction lingers true on stationary
                // viewport refreshes, which would permanently prevent stationary thin-lens ray-traced DOF from settling!).
                const bool dofMotionNow = forceInter || camMovedDof || gRtxDeformedThisFrame || gSetupTimeChangedThisFrame || isPlayingNow;
                const auto dofNowTp = std::chrono::steady_clock::now();
                if (dofMotionNow) {
                    gDofLastMotionTime = dofNowTp;
                }
                const double msSinceDofMotion = (gDofLastMotionTime.time_since_epoch().count() > 0)
                    ? std::chrono::duration<double, std::milli>(dofNowTp - gDofLastMotionTime).count()
                    : 1e9;
                const bool activeDragMotion = dofMotionNow || (msSinceDofMotion < 350.0);
                gDofPureFlags = (gRtxActiveThisFrame ? 1 : 0)
                              | (gHasAiToonBuckets ? 2 : 0)
                              | (gHasNonToonObjects ? 4 : 0)
                              | (gAlphaMode ? 8 : 0)
                              | (activeDragMotion ? 16 : 0)
                              | (isPlayingNow ? 32 : 0);
                // Stationary pure RTX PBR scenes -> true physical thin-lens ray-traced DOF!
                // Active camera drag / timeline scrub / deformation / playback / aiToon / hybrid / lines-before-effects
                // -> noise-free GPU Bokeh CameraDofPass so DLSS-RR stays active and 3D + outlines blur cleanly!
                const bool pureRtxStationary = gRtxActiveThisFrame && !gHasAiToonBuckets && !gHasNonToonObjects &&
                                               !activeDragMotion && !isPlayingNow && !drawLinesBeforeFx;
                gUseRaytracedDofThisFrame = pureRtxStationary;
                gUsePostDofThisFrame = !pureRtxStationary;
            }
            // Enable full-viewport post-composite DLSS-FG whenever playback is active with FG enabled
            // and the frame includes aiToon, non-toon, volumetric fog, volume meshes, lines-before-effects,
            // alpha outlines, post-DOF, or Post-Process so meshes + outlines + effects interpolate seamlessly together!
            const bool rtxHandlesAllScene = gRtxActiveThisFrame && gRtxHandlesAiToon;
            if (isPlayingNow && isInteractiveSetup && gRtxDlssFgMode != 0u &&
                (gRtxUpscaler == 1u || !gRtxActiveThisFrame || (!rtxHandlesAllScene && (gHasAiToonBuckets || gHasNonToonObjects)) || volFogActive || gRtxEngine.hasVolumeMesh() || gAlphaMode || gUsePostDofThisFrame || gPostProcess.enabled != 0 || drawLinesBeforeFx)) {
                if (ensureRtxEngineInitialized() && fullViewportFgMultiplierLimit() >= 2) {
                    gUseFullViewportFgThisFrame = true;
                }
            }

            // Slot 0: Directional shadow for aiToon (ONLY when VP2 OpenGL renders aiToon; skipped when DX12 RTX handles aiToon!)
            if (!rtxHandlesAllScene && gShadowShader && gHasAiToonBuckets && gLightCount > 0 && gLights[0].castShadows && gLights[0].shadowDensity > 0.0f) {
                bool needsShadowPass = false;
                if (prepareDirectionalShadow(needsShadowPass, inInteraction)) {
                    gShadowSlots[0].readyThisFrame = true;
                    if (needsShadowPass) {
                        shadowPasses[0].lightCam.mUseViewMatrix = true;
                        shadowPasses[0].lightCam.mViewMatrix = gShadowSlots[0].view;
                        shadowPasses[0].lightCam.mUseProjectionMatrix = true;
                        shadowPasses[0].lightCam.mProjectionMatrix = gShadowSlots[0].proj;
                        ops.push_back(&shadowPasses[0]);
                    }
                }
            }
            // Fallback VP2 PBR Multi-Light shadow slots & SkyVis (ONLY when hardware DXR RTX is NOT active!)
            if (gShadowShader && gHasPbrBuckets && !gRtxActiveThisFrame) {
                for (int i = 0; i < gPbrLightCount; ++i) {
                    const auto& lt = gPbrLights[i];
                    int s = lt.shadowSlot;
                    if (s < 0 || s >= kMaxShadowSlots || gShadowSlots[s].readyThisFrame) continue;
                    unsigned slotRes = (s == 0) ? gShadowRes : std::min<unsigned>(gShadowRes, 2048);
                    bool needsPass = false;
                    bool ok = false;
                    if (lt.type == 0) {
                        ok = prepareOrthoShadowSlot(s, lt.dirFlags, lt.shadowDensity, slotRes, needsPass, inInteraction);
                    } else if (lt.type == 2 || lt.type == 3) {
                        ok = preparePerspShadowSlot(s, lt, slotRes, needsPass, inInteraction);
                    }
                    if (ok) {
                        gShadowSlots[s].readyThisFrame = true;
                        if (needsPass) {
                            shadowPasses[s].lightCam.mUseViewMatrix = true;
                            shadowPasses[s].lightCam.mViewMatrix = gShadowSlots[s].view;
                            shadowPasses[s].lightCam.mUseProjectionMatrix = true;
                            shadowPasses[s].lightCam.mProjectionMatrix = gShadowSlots[s].proj;
                            ops.push_back(&shadowPasses[s]);
                        }
                    }
                }
                bool needsSkyVis = false;
                if (prepareSkyVisAtlas(needsSkyVis, inInteraction)) {
                    gSkyVisReadyThisFrame = true;
                    if (needsSkyVis) {
                        for (int k = 0; k < kSkyVisTiles; ++k) {
                            skyVisPasses[k].lightCam.mUseViewMatrix = true;
                            skyVisPasses[k].lightCam.mViewMatrix = gSkyVisView[k];
                            skyVisPasses[k].lightCam.mUseProjectionMatrix = true;
                            skyVisPasses[k].lightCam.mProjectionMatrix = gSkyVisProj[k];
                            ops.push_back(&skyVisPasses[k]);
                        }
                    }
                }
            }

            if (gHasNonToonObjects && !rtxHandlesAllScene) {
                applyBackgroundClear(toonBase);
                ops.push_back(&toonBase);
            } else {
                if (auto ctx = getFrameContext()) {
                    MFrameContext::BackgroundParams bg;
                    ctx->getBackgroundParameters(bg);
                    clearBgPass.c1[0] = bg.clearColor1.r; clearBgPass.c1[1] = bg.clearColor1.g; clearBgPass.c1[2] = bg.clearColor1.b; clearBgPass.c1[3] = bg.clearColor1.a;
                    clearBgPass.c2[0] = bg.clearColor2.r; clearBgPass.c2[1] = bg.clearColor2.g; clearBgPass.c2[2] = bg.clearColor2.b; clearBgPass.c2[3] = bg.clearColor2.a;
                    clearBgPass.gradient = bg.displayGradient;
                }
                ops.push_back(&clearBgPass);
            }

            if (gRtxActiveThisFrame) {
                ops.push_back(&rtxComposite);
            }

            bool needVp2ToonPass = (!gRtxActiveThisFrame) || (gHasAiToonBuckets && !gRtxHandlesAiToon);
            if (needVp2ToonPass) {
                if (!gForceMultiPass) {
                    const bool pushOpaque = gRtxActiveThisFrame ? gHasAiToonOpaque : gHasOpaqueToon;
                    const bool pushMultiOpaque = gRtxActiveThisFrame ? gHasAiToonMultiOpaque : gHasMultiShaderOpaque;
                    const bool pushTrans = gRtxActiveThisFrame ? gHasAiToonTransparent : gHasTransparentToon;
                    const bool pushMultiTrans = gRtxActiveThisFrame ? gHasAiToonMultiTransparent : gHasMultiShaderTransparent;
                    if (pushOpaque) {
                        ops.push_back(&toonSingle);
                    }
                    if (pushMultiOpaque) {
                        ops.push_back(&multiShaderOpaque);
                    }
                    if (pushTrans) {
                        ops.push_back(&toonTransparent);
                    }
                    if (pushMultiTrans) {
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
            }

            if (gAlphaMode) ops.push_back(&alphaDepth);
            if (drawLinesBeforeFx) {
                gPencilLinesDrawnThisFrame = true;
                ops.push_back(&pencilLines);
            }
            if (gRtxActiveThisFrame && (volFogActive || gRtxEngine.hasVolumeMesh())) ops.push_back(&rtxVolFog);
            if (gUsePostDofThisFrame) ops.push_back(&cameraDof);
            if (gPostProcess.enabled != 0) ops.push_back(&postProcess);
            if (gUseFullViewportFgThisFrame) ops.push_back(&fullViewportFg);
            // Cached viewport imagePlane detection & selection list (avoids 120ms full-scene VP2 traversal!):
            // - Free image planes live in the DAG (MItDag MFn::kImagePlane).
            // - Camera-attached image planes (e.g. filmgates) are DG nodes connected to cameraShape.imagePlane[*],
            //   drawn by VP2 when ONLY that camera's DAG path is in ImagePlanePass::objectSetOverride() (1 node vs 8,504 meshes!).
            if (gImagePlaneCacheRev != gBucketRevision ||
                (!(isPlaybackActive() || gSetupTimeChangedThisFrame) && (gFrameCounter - gImagePlaneCacheFrame) >= 120u)) {
                gOverlayImagePlaneCache.clear();
                MStatus ipSt;
                MItDag itIp(MItDag::kDepthFirst, MFn::kImagePlane, &ipSt);
                for (; ipSt && !itIp.isDone(); itIp.next()) {
                    MDagPath ipPath;
                    if (itIp.getPath(ipPath) && ipPath.isValid()) {
                        gOverlayImagePlaneCache.add(ipPath, MObject::kNullObj, true);
                    }
                }
                MItDag itCam(MItDag::kDepthFirst, MFn::kCamera, &ipSt);
                for (; ipSt && !itCam.isDone(); itCam.next()) {
                    MDagPath camPath;
                    if (!itCam.getPath(camPath) || !camPath.isValid()) continue;
                    MStatus cSt;
                    MFnDependencyNode fnCamNode(camPath.node(), &cSt);
                    if (!cSt) continue;
                    MPlug ipArr = fnCamNode.findPlug("imagePlane", true, &cSt);
                    if (!cSt || ipArr.numConnectedElements() == 0) continue;
                    bool hasAttached = false;
                    for (unsigned ei = 0; ei < ipArr.numElements(); ++ei) {
                        MPlug el = ipArr.elementByPhysicalIndex(ei);
                        if (el.isConnected()) {
                            hasAttached = true;
                            break;
                        }
                    }
                    if (hasAttached) {
                        gOverlayImagePlaneCache.add(camPath, MObject::kNullObj, true);
                    }
                }
                gHasOverlayImagePlanes = (gOverlayImagePlaneCache.length() > 0);
                gImagePlaneCacheRev = gBucketRevision;
                gImagePlaneCacheFrame = gFrameCounter;
            }
            if (gHasOverlayImagePlanes) {
                ops.push_back(&imagePlanePass);
            }

            if (gRtxActiveThisFrame) {
                if (hasActiveSelection) ops.push_back(&rtxSelectionWire);
                // Restrict OverlayPass to non-mesh UI items (+ component-selected meshes) so VP2 skips
                // traversing 100s of meshes and re-evaluating dirty VP2 shader swatches/ramps!
                if (!gWireOnShadedThisFrame && gRtxSelectionHighlight && !(gModelingToolActive && !gHasSelectedMeshComponents)) {
                    const bool playingOverlay = isPlaybackActive() || gSetupTimeChangedThisFrame;
                    if (gOverlayCacheRev != gBucketRevision ||
                        (!playingOverlay && (gOverlayCacheGeomGen != gSceneGeomGeneration || (gFrameCounter - gOverlayCacheFrame) >= 120u))) {
                        gOverlayNonMeshCache.clear();
                        gOverlayNonMeshTypeMask = 0ull;
                        gOverlayHasUnexcludableItem = false;
                        MStatus oSt;
                        MItDag itO(MItDag::kDepthFirst, MFn::kInvalid, &oSt);
                        for (; oSt && !itO.isDone(); itO.next()) {
                            MObject obj = itO.currentItem();
                            if (obj.hasFn(MFn::kMesh) || obj.hasFn(MFn::kTransform) || obj.hasFn(MFn::kWorld)) continue;
                            if (obj.hasFn(MFn::kLight) || obj.hasFn(MFn::kCamera) || obj.hasFn(MFn::kJoint) ||
                                obj.hasFn(MFn::kLocator) || obj.hasFn(MFn::kNurbsCurve) || obj.hasFn(MFn::kPluginLocatorNode)) {
                                bool isPluginLoc = obj.hasFn(MFn::kPluginLocatorNode);
                                MString typeNameStr;
                                if (isPluginLoc) {
                                    MFnDependencyNode fnLoc(obj);
                                    typeNameStr = fnLoc.typeName();
                                    if (gLinesBeforeEffects && typeNameStr == "reaToonViewport") continue;
                                }
                                MDagPath dp;
                                if (itO.getPath(dp) && dp.isValid()) {
                                    gOverlayNonMeshCache.add(dp, MObject::kNullObj, true);
                                    if (obj.hasFn(MFn::kLight)) {
                                        gOverlayNonMeshTypeMask |= MFrameContext::kExcludeLights;
                                    } else if (obj.hasFn(MFn::kCamera)) {
                                        gOverlayNonMeshTypeMask |= MFrameContext::kExcludeCameras;
                                    } else if (obj.hasFn(MFn::kJoint)) {
                                        gOverlayNonMeshTypeMask |= MFrameContext::kExcludeJoints;
                                    } else if (obj.hasFn(MFn::kNurbsCurve)) {
                                        gOverlayNonMeshTypeMask |= MFrameContext::kExcludeNurbsCurves;
                                    } else if (isPluginLoc) {
                                        std::string tn(typeNameStr.asChar());
                                        if (tn == "reaToonViewport") {
                                            gOverlayHasUnexcludableItem = true;
                                        } else if (tn.find("Light") != std::string::npos || tn.find("light") != std::string::npos) {
                                            gOverlayNonMeshTypeMask |= MFrameContext::kExcludeLights;
                                        } else {
                                            gOverlayNonMeshTypeMask |= (MFrameContext::kExcludeLocators | MFrameContext::kExcludePluginShapes);
                                        }
                                    } else if (obj.hasFn(MFn::kLocator)) {
                                        gOverlayNonMeshTypeMask |= MFrameContext::kExcludeLocators;
                                    }
                                }
                            }
                        }
                        gOverlayCacheRev = gBucketRevision;
                        gOverlayCacheGeomGen = gSceneGeomGeneration;
                        gOverlayCacheFrame = gFrameCounter;
                    }
                    if (!gFrameIsoActive && !gHasSelectedMeshComponents) {
                        // Zero-copy fast path: bind gOverlayNonMeshCache directly without cloning 1000s of rig items/frame!
                        gOverlayUseDirectCache = true;
                    } else if (gFrameIsoActive) {
                        gOverlayUseDirectCache = false;
                        filterSelectionListByIso(gOverlayNonMeshCache, gOverlayFrameSet, gFrameIsoKeys);
                        if (gHasSelectedMeshComponents) {
                            for (unsigned ci = 0; ci < compSelMeshes.length(); ++ci) {
                                MDagPath cp;
                                if (compSelMeshes.getDagPath(ci, cp) && isPathInIsoKeys(cp, gFrameIsoKeys)) {
                                    gOverlayFrameSet.add(cp, MObject::kNullObj, true);
                                }
                            }
                        }
                    } else {
                        gOverlayUseDirectCache = false;
                        gOverlayFrameSet = gOverlayNonMeshCache;
                        if (gHasSelectedMeshComponents) {
                            for (unsigned ci = 0; ci < compSelMeshes.length(); ++ci) {
                                MDagPath cp;
                                if (compSelMeshes.getDagPath(ci, cp)) gOverlayFrameSet.add(cp, MObject::kNullObj, true);
                            }
                        }
                    }
                    gUseOverlayObjectSet = true;
                }
            }
            {
                const MUint64 vpExcl = frameCtx ? frameCtx->objectTypeExclusions() : 0ull;
                const bool ovTypesHidden = frameCtx && !hasActiveSelection && !gOverlayHasUnexcludableItem &&
                    ((vpExcl & MFrameContext::kExcludeGrid) != 0ull) &&
                    ((gOverlayNonMeshTypeMask & ~vpExcl) == 0ull);
                const bool skipEmptyOv = !activeCameraHasGateDisplay() && gUseOverlayObjectSet && !gHasSelectedMeshComponents &&
                    (((gOverlayUseDirectCache ? gOverlayNonMeshCache.length() : gOverlayFrameSet.length()) == 0u) || ovTypesHidden);
                if (!skipEmptyOv) {
                    // During playback or timeline scrubbing, render non-mesh UI via pure OpenGL RtxFastOverlayPass (~0.1ms)
                    // instead of Maya's MSceneRender OverlayPass (which triggers ~85-92ms VP2 scene-wide DAG/instancer updates
                    // whenever any VP2 panel—such as Spacebar 4-panel view—has rendered the scene once!).
                    const bool useFastOv = gRtxActiveThisFrame && gUseOverlayObjectSet && !gHasSelectedMeshComponents &&
                        !gWireOnShadedThisFrame && !gOverlayHasUnexcludableItem &&
                        !(gModelingToolActive && !gHasSelectedMeshComponents) &&
                        (isPlayingNow || gSetupTimeChangedThisFrame);
                    ops.push_back(useFastOv ? static_cast<MRenderOperation*>(&fastOverlay) : static_cast<MRenderOperation*>(&overlay));
                }
            }
            ops.push_back(&hud);
            ops.push_back(&present);
        } else if (gToonEnabled && gRtxEnabled && !gShaderPath.empty() && (hasProxyOrInstancer || volFogActive)) {
            // Proxy-only / MASH-Instancer-only / Plain-Lambert Volumetric Fog scene
            updatePbrLightsAndSky();
            gRtxActiveThisFrame = syncRtxSceneFromMaya(panelDest, gFrameIsoActive, gFrameIsoKeys);
            if (gFrameDof.enabled && !gRtxCamIsOrtho) {
                gUsePostDofThisFrame = true;
            }
            if (isPlayingNow && isInteractiveSetup && gRtxDlssFgMode != 0u) {
                if (ensureRtxEngineInitialized() && fullViewportFgMultiplierLimit() >= 2) {
                    gUseFullViewportFgThisFrame = true;
                }
            }
            applyBackgroundClear(stdScene);
            ops.push_back(&stdScene);
            if (gRtxActiveThisFrame) {
                ops.push_back(&rtxComposite);
            }
            if (gAlphaMode) ops.push_back(&alphaDepth);
            if (drawLinesBeforeFx) {
                gPencilLinesDrawnThisFrame = true;
                ops.push_back(&pencilLines);
            }
            if (gRtxActiveThisFrame && (volFogActive || gRtxEngine.hasVolumeMesh())) {
                ops.push_back(&rtxVolFog);
            }
            if (gUsePostDofThisFrame) ops.push_back(&cameraDof);
            if (gPostProcess.enabled != 0) ops.push_back(&postProcess);
            if (gUseFullViewportFgThisFrame) ops.push_back(&fullViewportFg);
            gHasOverlayImagePlanes = false;
            {
                MStatus ipSt;
                MItDependencyNodes itIp(MFn::kImagePlane, &ipSt);
                if (ipSt && !itIp.isDone()) gHasOverlayImagePlanes = true;
            }
            if (gHasOverlayImagePlanes) ops.push_back(&imagePlanePass);
            if (gRtxActiveThisFrame) ops.push_back(&rtxSelectionWire);
            ops.push_back(&overlay);
            ops.push_back(&hud);
            ops.push_back(&present);
        } else if (gAlphaMode) {
            if (gFrameDof.enabled && !gRtxCamIsOrtho) {
                gUsePostDofThisFrame = true;
            }
            if (isPlayingNow && isInteractiveSetup && gRtxDlssFgMode != 0u) {
                if (ensureRtxEngineInitialized() && fullViewportFgMultiplierLimit() >= 2) {
                    gUseFullViewportFgThisFrame = true;
                }
            }
            applyBackgroundClear(alphaSurface);
            ops.push_back(&alphaSurface);
            ops.push_back(&alphaDepth);
            if (drawLinesBeforeFx) {
                gPencilLinesDrawnThisFrame = true;
                ops.push_back(&pencilLines);
            }
            if (gUsePostDofThisFrame) ops.push_back(&cameraDof);
            if (gPostProcess.enabled != 0) ops.push_back(&postProcess);
            if (gUseFullViewportFgThisFrame) ops.push_back(&fullViewportFg);
            ops.push_back(&overlay);
            ops.push_back(&hud);
            ops.push_back(&present);
        } else {
            if (gFrameDof.enabled && !gRtxCamIsOrtho) {
                gUsePostDofThisFrame = true;
            }
            if (isPlayingNow && isInteractiveSetup && gRtxDlssFgMode != 0u) {
                if (ensureRtxEngineInitialized() && fullViewportFgMultiplierLimit() >= 2) {
                    gUseFullViewportFgThisFrame = true;
                }
            }
            applyBackgroundClear(stdScene);
            ops.push_back(&stdScene);
            if (gUsePostDofThisFrame) ops.push_back(&cameraDof);
            if (gPostProcess.enabled != 0) ops.push_back(&postProcess);
            if (gUseFullViewportFgThisFrame) ops.push_back(&fullViewportFg);
            ops.push_back(&hud);
            ops.push_back(&present);
        }

        gFrameProf.setupTotalMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - tSetupStart).count();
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

extern "C" __declspec(dllexport) void rp_toon_set_dof_enabled(int enabled) {
    bool next = (enabled != 0);
    if (gDofSettingEnabled != next) {
        gDofSettingEnabled = next;
        gRtxEngine.resetAccumulation();
    }
}

extern "C" __declspec(dllexport) int rp_toon_get_dof_enabled() {
    return gDofSettingEnabled ? 1 : 0;
}

extern "C" __declspec(dllexport) void rp_toon_set_post_process(const float* p, int count) {
    if (!p || count <= 0) {
        gPostProcess = PostProcessParams();
        return;
    }
    auto at = [&](int idx, float defVal) -> float {
        return (idx < count && std::isfinite(p[idx])) ? p[idx] : defVal;
    };
    gPostProcess.enabled = (at(0, 0.0f) >= 0.5f) ? 1 : 0;
    gPostProcess.bloomEnabled = (at(1, 1.0f) >= 0.5f) ? 1 : 0;
    gPostProcess.bloomThreshold = std::clamp(at(2, 1.0f), 0.0f, 20.0f);
    gPostProcess.bloomSoftKnee = std::clamp(at(3, 0.5f), 0.0f, 1.0f);
    gPostProcess.bloomIntensity = std::clamp(at(4, 0.35f), 0.0f, 8.0f);
    gPostProcess.bloomRadius = std::clamp(at(5, 1.0f), 0.1f, 3.5f);
    gPostProcess.bloomTint[0] = std::clamp(at(6, 1.0f), 0.0f, 4.0f);
    gPostProcess.bloomTint[1] = std::clamp(at(7, 1.0f), 0.0f, 4.0f);
    gPostProcess.bloomTint[2] = std::clamp(at(8, 1.0f), 0.0f, 4.0f);
    gPostProcess.colorEnabled = (at(9, 1.0f) >= 0.5f) ? 1 : 0;
    gPostProcess.toneMapMode = std::clamp(static_cast<int>(std::round(at(10, 0.0f))), 0, 3);
    gPostProcess.exposure = std::clamp(at(11, 0.0f), -6.0f, 6.0f);
    gPostProcess.contrast = std::clamp(at(12, 1.0f), 0.1f, 3.0f);
    gPostProcess.saturation = std::clamp(at(13, 1.0f), 0.0f, 3.0f);
    gPostProcess.temperature = std::clamp(at(14, 0.0f), -1.0f, 1.0f);
    gPostProcess.tint = std::clamp(at(15, 0.0f), -1.0f, 1.0f);
    gPostProcess.lift[0] = std::clamp(at(16, 0.0f), -0.5f, 0.5f);
    gPostProcess.lift[1] = std::clamp(at(17, 0.0f), -0.5f, 0.5f);
    gPostProcess.lift[2] = std::clamp(at(18, 0.0f), -0.5f, 0.5f);
    gPostProcess.gamma[0] = std::clamp(at(19, 1.0f), 0.1f, 3.0f);
    gPostProcess.gamma[1] = std::clamp(at(20, 1.0f), 0.1f, 3.0f);
    gPostProcess.gamma[2] = std::clamp(at(21, 1.0f), 0.1f, 3.0f);
    gPostProcess.gain[0] = std::clamp(at(22, 1.0f), 0.0f, 4.0f);
    gPostProcess.gain[1] = std::clamp(at(23, 1.0f), 0.0f, 4.0f);
    gPostProcess.gain[2] = std::clamp(at(24, 1.0f), 0.0f, 4.0f);
    gPostProcess.vignetteEnabled = (at(25, 0.0f) >= 0.5f) ? 1 : 0;
    gPostProcess.vignetteIntensity = std::clamp(at(26, 0.35f), 0.0f, 1.0f);
    gPostProcess.vignetteSmoothness = std::clamp(at(27, 0.5f), 0.05f, 1.0f);
    gPostProcess.vignetteRoundness = std::clamp(at(28, 1.0f), 0.1f, 1.0f);
    gPostProcess.vignetteColor[0] = std::clamp(at(29, 0.0f), 0.0f, 2.0f);
    gPostProcess.vignetteColor[1] = std::clamp(at(30, 0.0f), 0.0f, 2.0f);
    gPostProcess.vignetteColor[2] = std::clamp(at(31, 0.0f), 0.0f, 2.0f);
    gPostProcess.chromaticAberration = std::clamp(at(32, 0.0f), 0.0f, 2.0f);
    gPostProcess.sharpen = std::clamp(at(33, 0.0f), 0.0f, 2.0f);
    gPostProcess.grainIntensity = std::clamp(at(34, 0.0f), 0.0f, 1.0f);
    gPostProcess.grainSize = std::clamp(at(35, 1.0f), 0.5f, 4.0f);
    gPostProcess.fogEnabled = (at(36, 0.0f) >= 0.5f) ? 1 : 0;
    gPostProcess.fogDensity = std::clamp(at(37, 0.15f), 0.0f, 5.0f);
    gPostProcess.fogStart = std::clamp(at(38, 10.0f), 0.0f, 100000.0f);
    gPostProcess.fogMaxOpacity = std::clamp(at(39, 0.85f), 0.0f, 1.0f);
    gPostProcess.fogHeight = std::clamp(at(40, 0.0f), -100000.0f, 100000.0f);
    gPostProcess.fogHeightFalloff = std::clamp(at(41, 0.0f), 0.0f, 5.0f);
    gPostProcess.fogColor[0] = std::clamp(at(42, 0.62f), 0.0f, 4.0f);
    gPostProcess.fogColor[1] = std::clamp(at(43, 0.76f), 0.0f, 4.0f);
    gPostProcess.fogColor[2] = std::clamp(at(44, 0.94f), 0.0f, 4.0f);
    gPostProcess.fogAffectBackground = std::clamp(at(45, 0.0f), 0.0f, 1.0f);
}

extern "C" __declspec(dllexport) const char* rp_toon_get_post_process_status() {
    static std::string sBuf;
    char buf[256] = {};
    snprintf(buf, sizeof(buf), "enabled=%d diag=%s", gPostProcess.enabled, gPostDiagStr.c_str());
    sBuf = buf;
    return sBuf.c_str();
}

extern "C" __declspec(dllexport) const char* rp_toon_get_dof_status() {
    static std::string sBuf;
    char buf[384] = {};
    snprintf(
        buf, sizeof(buf),
        "setting=%d active=%d mode=%s flags=0x%X focus=%.3f aperR=%.4f blades=%u rot=%.1f curv=%.2f aspect=%.2f diag=%s",
        gDofSettingEnabled ? 1 : 0,
        gFrameDof.enabled ? 1 : 0,
        gUseRaytracedDofThisFrame ? "raytraced" : (gUsePostDofThisFrame ? "gpu_bokeh" : "off"),
        gDofPureFlags,
        gFrameDof.focusDist,
        gFrameDof.apertureRadius,
        gFrameDof.blades,
        gFrameDof.rotationRad * (180.0f / 3.14159265359f),
        gFrameDof.curvature,
        gFrameDof.aspectRatio,
        gDofDiagStr.c_str()
    );
    sBuf = buf;
    return sBuf.c_str();
}

extern "C" __declspec(dllexport) int rp_toon_get_enabled() {
    return gToonEnabled ? 1 : 0;
}

extern "C" __declspec(dllexport) void rp_toon_set_shadows_enabled(int enabled) {
    gShadowsEnabled = (enabled != 0);
    if (gShadowsEnabled) {
        for (int s = 0; s < kMaxShadowSlots; ++s) gShadowSlots[s].valid = false;
    }
}

extern "C" __declspec(dllexport) int rp_toon_get_shadows_enabled() {
    return gShadowsEnabled ? 1 : 0;
}

extern "C" __declspec(dllexport) void rp_toon_set_shadow_res(unsigned res) {
    if (res >= 512 && res <= 4096 && gShadowRes != res) {
        gShadowRes = res;
        for (int s = 0; s < kMaxShadowSlots; ++s) gShadowSlots[s].valid = false;
    }
}

extern "C" __declspec(dllexport) void rp_toon_set_python_dirty(int dirty) {
    gPythonNeedsSetup = (dirty != 0);
}

extern "C" __declspec(dllexport) void rp_toon_invalidate_shadows() {
    ++gSceneGeomGeneration;
    for (int s = 0; s < kMaxShadowSlots; ++s) gShadowSlots[s].valid = false;
    gSkyVisValid = false;
}

extern "C" __declspec(dllexport) void rp_toon_invalidate_lights() {
    gCachedDirLightRev = ~0u;
    gCachedPbrLightRev = ~0u;
    for (int s = 0; s < kMaxShadowSlots; ++s) gShadowSlots[s].valid = false;
    gSkyVisValid = false;
    gRtxEngine.resetSamplesOnly();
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

extern "C" __declspec(dllexport) void rp_toon_set_quad_draw_override(int mode) {
    gQuadDrawOverrideMode = (mode < 0) ? -1 : (mode ? 1 : 0);
}

extern "C" __declspec(dllexport) int rp_toon_get_quad_draw_active() {
    if (gQuadDrawOverrideMode < 0) refreshQuadDrawState();
    return ((gQuadDrawOverrideMode >= 0) ? (gQuadDrawOverrideMode != 0) : gQuadDrawActive) ? 1 : 0;
}

extern "C" __declspec(dllexport) void rp_toon_set_default_mat_override(int mode) {
    gDefaultMatOverrideMode = (mode < 0) ? -1 : (mode ? 1 : 0);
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

extern "C" __declspec(dllexport) const char* rp_toon_last_frame_profile() {
    char buf[768];
    std::snprintf(
        buf, sizeof(buf),
        "tot=%.2f setup=%.2f vis=%.2f staticH=%.2f dynCpu=%.2f rtxSync=%.2f base=%.2f rtxRender=%.2f rtxGl=%.2f fg=%.2f toon=%.2f multi=%.2f trans=%.2f imgP=%.2f ov=%.2f zc=%d",
        gFrameProf.overrideTotalMs, gFrameProf.setupTotalMs, gFrameProf.visHashMs,
        gFrameProf.staticHashMs, gFrameProf.dynCpuMs, gFrameProf.rtxSyncMs,
        gFrameProf.basePassMs, gFrameProf.rtxRenderMs, gFrameProf.rtxGlMs, gFrameProf.fullFgMs,
        gFrameProf.toonPassMs, gFrameProf.multiPassMs, gFrameProf.transPassMs, gFrameProf.imgPlaneMs,
        gFrameProf.ovPassMs, gRtxLastFrameZeroCopy ? 1 : 0
    );
    gFrameProfStr = buf;
    return gFrameProfStr.c_str();
}

extern "C" __declspec(dllexport) const char* rp_toon_last_op_timings() {
    return gLastOpTimings.c_str();
}

extern "C" __declspec(dllexport) const char* rp_toon_rtx_zero_copy_status() {
    static std::string sZcStatus;
    sZcStatus = gGlInterop.statusString();
    return sZcStatus.c_str();
}

extern "C" __declspec(dllexport) void rp_toon_set_texture(unsigned id, const float* rgba, unsigned w, unsigned h, unsigned rev) {
    if (id >= 2048 || !rgba || !w || !h || w > 4096 || h > 4096) return;
    if (gTextures.size() <= id) gTextures.resize(static_cast<size_t>(id) + 1);
    auto& slot = gTextures[id];
    if (!slot.isMaskR8 && slot.revision == rev && slot.width == w && slot.height == h && slot.uploaded == rev) return;
    slot.isMaskR8 = false;
    std::vector<uint8_t>().swap(slot.r8);
    slot.width = w;
    slot.height = h;
    slot.revision = rev;
    const size_t totalFloats = static_cast<size_t>(w) * static_cast<size_t>(h) * 4u;
    slot.rtxRgba16f.resize(totalFloats);
    if (totalFloats >= 131072u) {
        constexpr size_t kChunk = 65536u;
        const uint32_t nChunks = static_cast<uint32_t>((totalFloats + kChunk - 1u) / kChunk);
        uint16_t* dstHalf = slot.rtxRgba16f.data();
        gWorkerPool.parallelFor(nChunks, [&](uint32_t ci) {
            const size_t off = static_cast<size_t>(ci) * kChunk;
            const size_t cnt = std::min(kChunk, totalFloats - off);
            convertFloatToHalfVp(rgba + off, dstHalf + off, cnt);
        });
    } else {
        convertFloatToHalfVp(rgba, slot.rtxRgba16f.data(), totalFloats);
    }
    // Keep float32 copy ONLY for 1D ramps (h == 1, tiny 4 KB); 2D textures use rtxRgba16f for BOTH DXR and VP2!
    if (h <= 1) {
        slot.rgba.assign(rgba, rgba + totalFloats);
    } else {
        std::vector<float>().swap(slot.rgba);
    }
    std::vector<uint8_t>().swap(slot.rtxRgba8);
}

extern "C" __declspec(dllexport) void rp_toon_set_texture_r8(unsigned id, const uint8_t* r8, unsigned w, unsigned h, unsigned rev) {
    if (id >= 2048 || !r8 || !w || !h || w > 4096 || h > 4096) return;
    if (gTextures.size() <= id) gTextures.resize(static_cast<size_t>(id) + 1);
    auto& slot = gTextures[id];
    if (slot.isMaskR8 && slot.revision == rev && slot.width == w && slot.height == h && slot.uploaded == rev) return;
    slot.isMaskR8 = true;
    std::vector<float>().swap(slot.rgba);
    std::vector<uint16_t>().swap(slot.rtxRgba16f);
    slot.width = w;
    slot.height = h;
    slot.revision = rev;
    size_t npx = static_cast<size_t>(w) * h;
    slot.r8.assign(r8, r8 + npx);
    slot.rtxRgba8.resize(npx * 4);
    for (size_t i = 0; i < npx; ++i) {
        uint8_t v = r8[i];
        slot.rtxRgba8[i * 4 + 0] = v;
        slot.rtxRgba8[i * 4 + 1] = v;
        slot.rtxRgba8[i * 4 + 2] = v;
        slot.rtxRgba8[i * 4 + 3] = 255;
    }
}

extern "C" __declspec(dllexport) void rp_toon_clear_udim_sets() {
    gUdimSlots.clear();
}

extern "C" __declspec(dllexport) int rp_toon_set_udim_set(
    unsigned udimIdx, int minU, int minV, int cols, int rows,
    const int* tileTexIds, int count, int fallbackTexId
) {
    if (udimIdx >= reatoon_rtx::kMaxUdimSets) return -1;
    if (cols <= 0 || rows <= 0 || cols > 64 || rows > 64) return -1;
    const size_t need = static_cast<size_t>(cols) * static_cast<size_t>(rows);
    if (!tileTexIds || count < static_cast<int>(need)) return -1;
    if (gUdimSlots.size() <= udimIdx) gUdimSlots.resize(static_cast<size_t>(udimIdx) + 1u);
    auto& slot = gUdimSlots[udimIdx];
    slot.minU = minU;
    slot.minV = minV;
    slot.cols = cols;
    slot.rows = rows;
    slot.fallbackTexId = (fallbackTexId >= 0 && fallbackTexId < reatoon_rtx::kUdimTexIdBase) ? fallbackTexId : -1;
    slot.tiles.resize(need);
    for (size_t i = 0; i < need; ++i) {
        int tid = tileTexIds[i];
        slot.tiles[i] = (tid >= 0 && tid < reatoon_rtx::kUdimTexIdBase) ? tid : -1;
    }
    return reatoon_rtx::kUdimTexIdBase + static_cast<int>(udimIdx);
}

extern "C" __declspec(dllexport) void rp_toon_release_gpu() {
    waitRtxPreinit();
    gRtxAsync.waitIdle();
    gRtxAsync.discardCompleted();
    gRtxActiveThisFrame = false;
    releaseToonShaders();
    releaseShadowResources();
    releaseTextures();
    releaseRtxGlResources();
    gRtxUploadedRev = ~0u;
    gRtxUploadedGeomGen = ~0u;
    gRtxUploadedVisHash = 0ull;
    gRtxUploadedHasIso = false;
    gRtxUploadedProxyRev = ~0u;
    gRtxUploadedInstHash = 0ull;
    gRtxUploadedMatRev = ~0u;
    gRtxUploadedHasAnyMesh = false;
    gRtxHasBaseLayout = false;
    gLastRtxSyncTime = -1e30;
    gLastRtxSyncFrame = 0u;
    gLastRtxSyncSelHash = 0ull;
    gArnoldOptsResolved = false;
    gArnoldOptsHandle = MObjectHandle();
    gRtxBaseStaticMeshes.clear();
    gRtxBaseDynKeys.clear();
    gRtxOverlayPoseHashes.clear();
    resetRtxLightLinkObjs();
    gRtxBaseNonToonCount = 0u;
    gRtxBaseNonToonHash = 0ull;
    gRtxBaseProxyInstHash = 0ull;
    gEditBucketIdx = -1;
    gEditedBucketPrevOpaque.clear();
    gRtxDeformedThisFrame = false;
    gRtxConsecDeformFrames = 0u;
    gRtxLastFrameHalfRes = false;
    gRtxPrevFrameFastMotion = false;
    gRtxPrevCamVpValid = false;
    gRtxImagerEnabled = false;
    gRtxImagerExposureMul = 1.0f;
    gRtxImagerSat = 1.0f;
    gRtxImagerContrast = 1.0f;
    gRtxImagerPivot = 0.18f;
    gRtxDynamicMeshKeys.clear();
    gRtxOverlayDynKeys.clear();
    gRtxStaticPoseHashes.clear();
    gRtxStaticQuickHashes.clear();
    gRtxMeshGeomCache.clear();
    gRtxDynGeomCache.clear();
    gCachedDirLightPaths.clear();
    gCachedDirLightRev = ~0u;
    gCachedPbrLightPaths.clear();
    gCachedPbrLightRev = ~0u;
    gCachedHasInstancers = false;
    gCachedInstRev = ~0u;
    gRtxDynBindings.clear();
    gRtxDynVerts.clear();
    gRtxOverlayDynBindings.clear();
    gRtxOverlayDynVerts.clear();
    gRtxPendingProxyAssets.clear();
    gRtxActiveProxyAssets.clear();
    gRtxPendingProxyNodes.clear();
    gRtxActiveProxyNodes.clear();
    gRtxProxyNodeByDagKey.clear();
    gRtxLiveProxies.clear();
    gRtxLiveInstancers.clear();
    gRtxLiveRigidMeshes.clear();
    gRtxLiveMeshLights.clear();
    gRtxRigidAnimKeys.clear();
    gRtxActiveToonData.clear();
    gRtxEngine.resetAccumulation();
    gActiveBuckets.clear();
    gPendingBuckets.clear();
    gActiveMeshMap.clear();
    gPendingMeshMap.clear();
    gActiveToonObjects.clear();
    gActiveOpaqueToonObjects.clear();
    gActiveTransparentToonObjects.clear();
    gActiveAiToonAllObjects.clear();
    gActiveAiToonOpaqueObjects.clear();
    gActiveAiToonTransparentObjects.clear();
    gShadowCasterObjects.clear();
    gPendingToonObjects.clear();
    gNonToonObjects.clear();
    gQuadDrawBgObjects.clear();
    gQuadDrawActiveObjects.clear();
    gOverlayNonMeshCache.clear();
    gOverlayImagePlaneCache.clear();
    gOverlayFrameSet.clear();
    gUseOverlayObjectSet = false;
    gHasOverlayImagePlanes = false;
    gOverlayCacheRev = ~0u;
    gOverlayCacheGeomGen = ~0u;
    gOverlayCacheFrame = ~0u;
    gHasQuadDrawBg = false;
    gHasQuadDrawActive = false;
    gHasOpaqueToon = false;
    gHasTransparentToon = false;
    gHasMultiShaderOpaque = false;
    gHasMultiShaderTransparent = false;
    gHasAiToonOpaque = false;
    gHasAiToonTransparent = false;
    gHasAiToonMultiOpaque = false;
    gHasAiToonMultiTransparent = false;
    gHasNonToonObjects = false;
    gHasPbrBuckets = false;
    gSkyIblUploaded = false;
    gSkyDomeActive = false;
    gSkyEnvTexId = -1;
    gUploadedRevision = ~0u;
    gUploadedMatRev = ~0u;
    gPythonNeedsSetup = true;
}

static ToonBucket* getEditableBucket() {
    if (gEditBucketIdx >= 0 && static_cast<size_t>(gEditBucketIdx) < gPendingBuckets.size()) {
        return gPendingBuckets[static_cast<size_t>(gEditBucketIdx)].get();
    }
    return gPendingBuckets.empty() ? nullptr : gPendingBuckets.back().get();
}

static bool isMaterialParamsNonOpaque(const MaterialParams& p) {
    return (p.pbrScalarOpacity < 0.995f) || (p.opacityTexId >= 0);
}

extern "C" __declspec(dllexport) void rp_toon_preinit_rtx_async(const char* shaderDir) {
    if (!gRtxEnabled) return;
    std::string dir = shaderDir ? shaderDir : "";
    if (dir.empty() && !gShaderPath.empty()) {
        dir = gShaderPath;
        size_t pos = dir.find_last_of("\\/");
        if (pos != std::string::npos) dir = dir.substr(0, pos);
    }
    if (!dir.empty()) {
        startRtxPreinitAsync(dir);
    }
}

extern "C" __declspec(dllexport) int rp_toon_begin_material_update(int bucketIdx) {
    if (bucketIdx < 0 || static_cast<size_t>(bucketIdx) >= gPendingBuckets.size() || !gPendingBuckets[bucketIdx]) {
        gEditBucketIdx = -1;
        return 0;
    }
    bool prevNonOpaque = isMaterialParamsNonOpaque(gPendingBuckets[bucketIdx]->params);
    gEditedBucketPrevOpaque.emplace_back(bucketIdx, prevNonOpaque);
    gEditBucketIdx = bucketIdx;
    return 1;
}

extern "C" __declspec(dllexport) int rp_toon_end_materials_only() {
    gEditBucketIdx = -1;
    bool opacityChanged = false;
    for (const auto& item : gEditedBucketPrevOpaque) {
        int idx = item.first;
        bool prevNonOpaque = item.second;
        if (idx < 0 || static_cast<size_t>(idx) >= gPendingBuckets.size() || !gPendingBuckets[idx]) continue;
        bool nowNonOpaque = isMaterialParamsNonOpaque(gPendingBuckets[idx]->params);
        if (nowNonOpaque != prevNonOpaque) opacityChanged = true;
        if (static_cast<size_t>(idx) < gActiveBuckets.size() && gActiveBuckets[idx]) {
            const auto& prevP = gActiveBuckets[idx]->params;
            const auto& nextP = gPendingBuckets[idx]->params;
            if (prevP.dispTexId != nextP.dispTexId || prevP.dispMode != nextP.dispMode ||
                std::fabs(prevP.dispScale - nextP.dispScale) > 1e-7f) {
                opacityChanged = true;
            }
            gActiveBuckets[idx]->params = nextP;
        }
    }
    gEditedBucketPrevOpaque.clear();
    if (opacityChanged || gActiveBuckets.size() != gPendingBuckets.size()) {
        ++gBucketRevision;
        return 0;
    }
    ++gMaterialRevision;
    return 1;
}

extern "C" __declspec(dllexport) void rp_toon_begin() {
    gEditBucketIdx = -1;
    gEditedBucketPrevOpaque.clear();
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
    const bool inPlaceEdit = (gEditBucketIdx >= 0 && static_cast<size_t>(gEditBucketIdx) < gPendingBuckets.size() && gPendingBuckets[gEditBucketIdx]);
    const bool isTombstone = (!inPlaceEdit && newlineTargets && std::strcmp(newlineTargets, "__TOMBSTONE__") == 0);
    if (!inPlaceEdit && !isTombstone && (!newlineTargets || !newlineTargets[0])) return 0;

    int bucketIdx = inPlaceEdit ? gEditBucketIdx : static_cast<int>(gPendingBuckets.size());
    std::unique_ptr<ToonBucket> newBucket;
    ToonBucket* bucket = nullptr;
    if (inPlaceEdit) {
        bucket = gPendingBuckets[gEditBucketIdx].get();
        bucket->params = MaterialParams{};
    } else {
        newBucket = std::make_unique<ToonBucket>();
        bucket = newBucket.get();
        bucket->name = name ? name : "";
    }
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

    if (inPlaceEdit) {
        return 1;
    }
    if (isTombstone) {
        gPendingBuckets.push_back(std::move(newBucket));
        return 1;
    }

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
    gPendingBuckets.push_back(std::move(newBucket));
    return 1;
}

extern "C" __declspec(dllexport) void rp_toon_set_last_bucket_extra(
    int shadowFacingTexId,
    int highlightFacingTexId,
    int highlightSource
) {
    auto* tb = getEditableBucket();
    if (!tb) return;
    auto& p = tb->params;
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
    auto* tb = getEditableBucket();
    if (!tb) return;
    auto& p = tb->params;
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
    auto* tb = getEditableBucket();
    if (!tb) return;
    auto& p = tb->params;
    p.specAnisotropy = specAnisotropy;
    p.specRotation = specRotation;
}

extern "C" __declspec(dllexport) void rp_toon_set_last_bucket_pbr(
    float diffuseRoughness,
    float metalness,
    float specIOR,
    float subsurface,
    float coatWeight,
    float coatRoughness,
    float coatIOR,
    const float* coatColor,
    float sheenWeight,
    float sheenRoughness,
    const float* sheenColor,
    float scalarOpacity,
    int alphaCutout,
    int normalTexId,
    float normalStrength,
    int pbrMapsTexId
) {
    auto* tb = getEditableBucket();
    if (!tb) return;
    auto& p = tb->params;
    p.pbrDiffuseRoughness = diffuseRoughness;
    p.pbrMetalness = metalness;
    p.pbrSpecIOR = specIOR;
    p.pbrSubsurface = subsurface;
    p.pbrCoatWeight = coatWeight;
    p.pbrCoatRoughness = coatRoughness;
    p.pbrCoatIOR = coatIOR;
    if (coatColor) { p.pbrCoatColor[0] = coatColor[0]; p.pbrCoatColor[1] = coatColor[1]; p.pbrCoatColor[2] = coatColor[2]; }
    p.pbrSheenWeight = sheenWeight;
    p.pbrSheenRoughness = sheenRoughness;
    if (sheenColor) { p.pbrSheenColor[0] = sheenColor[0]; p.pbrSheenColor[1] = sheenColor[1]; p.pbrSheenColor[2] = sheenColor[2]; }
    p.pbrScalarOpacity = scalarOpacity;
    p.pbrAlphaCutout = (alphaCutout != 0);
    p.normalTexId = normalTexId;
    p.normalStrength = normalStrength;
    p.pbrMapsTexId = pbrMapsTexId;
    // Alpha-cutout foliage stays in opaque pass (depth write + no sort issues); soft opacity uses transparent pass
    if (p.toonMode == 2) {
        p.isTransparent = (!p.pbrAlphaCutout) && ((p.opacitySource != 0) || (p.pbrScalarOpacity < 0.995f));
    }
}

extern "C" __declspec(dllexport) void rp_toon_set_last_bucket_rtx_detail(
    int baseUvSet,
    int detailTexId,
    int detailUvSet,
    int detailBlendMode,
    float detailAlpha
) {
    auto* tb = getEditableBucket();
    if (!tb) return;
    auto& p = tb->params;
    p.rtxBaseUvSet = baseUvSet;
    p.rtxDetailTexId = detailTexId;
    p.rtxDetailUvSet = detailUvSet;
    p.rtxDetailBlendMode = detailBlendMode;
    p.rtxDetailAlpha = detailAlpha;
}

extern "C" __declspec(dllexport) void rp_toon_set_last_bucket_pbr_trans_sss(
    float transmission,
    const float* transColor,
    float transDepth,
    const float* transScatter,
    float transScatterAniso,
    float transExtraRough,
    int transTexId,
    const float* sssRadius,
    float sssScale,
    float sssAniso,
    int sssType,
    int thinWalled
) {
    auto* tb = getEditableBucket();
    if (!tb) return;
    auto& p = tb->params;
    p.pbrTransmission = std::clamp(transmission, 0.0f, 1.0f);
    if (transColor) { p.pbrTransColor[0] = transColor[0]; p.pbrTransColor[1] = transColor[1]; p.pbrTransColor[2] = transColor[2]; }
    p.pbrTransDepth = std::max(0.0f, transDepth);
    if (transScatter) { p.pbrTransScatter[0] = transScatter[0]; p.pbrTransScatter[1] = transScatter[1]; p.pbrTransScatter[2] = transScatter[2]; }
    p.pbrTransScatterAniso = std::clamp(transScatterAniso, -0.95f, 0.95f);
    p.pbrTransExtraRough = std::clamp(transExtraRough, 0.0f, 1.0f);
    p.pbrTransTexId = transTexId;
    if (sssRadius) { p.pbrSssRadius[0] = sssRadius[0]; p.pbrSssRadius[1] = sssRadius[1]; p.pbrSssRadius[2] = sssRadius[2]; }
    p.pbrSssScale = std::max(0.0f, sssScale);
    p.pbrSssAniso = std::clamp(sssAniso, -0.95f, 0.95f);
    p.pbrSssType = sssType;
    p.pbrThinWalled = ((thinWalled & 1) != 0);
    p.pbrIsVolume = ((thinWalled & 2) != 0);
}

extern "C" __declspec(dllexport) void rp_toon_set_last_bucket_pbr_optics(
    float thinFilmThickness,
    float thinFilmIOR,
    float transDispersion
) {
    auto* tb = getEditableBucket();
    if (!tb) return;
    auto& p = tb->params;
    p.pbrThinFilmThickness = std::max(0.0f, thinFilmThickness);
    p.pbrThinFilmIOR = (thinFilmIOR >= 1.0f) ? thinFilmIOR : 1.5f;
    p.pbrTransDispersion = std::max(0.0f, transDispersion);
}

extern "C" __declspec(dllexport) void rp_toon_set_last_bucket_displacement(
    int dispTexId,
    float dispScale,
    int dispMode
) {
    auto* tb = getEditableBucket();
    if (!tb) return;
    auto& p = tb->params;
    p.dispTexId = dispTexId;
    p.dispScale = dispScale;
    p.dispMode = dispMode;
}

extern "C" __declspec(dllexport) void rp_toon_set_last_bucket_rtx_proj_extras(
    int coatTexId,
    int transProjLocalIdx,
    int numProjLayers,
    const float* matrices16,
    const float* colors3,
    const float* alphas,
    const int* colorTexIds,
    const int* projTexIds,
    const int* uvMaskTexIds,
    const unsigned int* flags,
    const float* outsideVals
) {
    auto* tb = getEditableBucket();
    if (!tb) return;
    auto& p = tb->params;
    p.pbrCoatTexId = coatTexId;
    p.pbrTransProjLocalIdx = transProjLocalIdx;
    p.rtxProjLayers.clear();
    if (numProjLayers > 0 && matrices16 && colors3 && alphas && colorTexIds && projTexIds && uvMaskTexIds && flags && outsideVals) {
        p.rtxProjLayers.reserve(static_cast<size_t>(numProjLayers));
        for (int i = 0; i < numProjLayers; ++i) {
            reatoon_rtx::RtxWorldProjLayer pl = {};
            std::memcpy(pl.worldToProjUv, matrices16 + i * 16, 16 * sizeof(float));
            pl.color[0] = colors3[i * 3 + 0];
            pl.color[1] = colors3[i * 3 + 1];
            pl.color[2] = colors3[i * 3 + 2];
            pl.alpha = alphas[i];
            pl.colorTexIdx = colorTexIds[i];
            pl.projTexIdx = projTexIds[i];
            pl.uvMaskTexIdx = uvMaskTexIds[i];
            pl.flags = flags[i];
            pl.outsideVal = outsideVals[i];
            p.rtxProjLayers.push_back(pl);
        }
    }
}

extern "C" __declspec(dllexport) void rp_toon_set_sky_ibl(
    int enabled,
    int envTexId,
    float bandCount,
    const float* sh27
) {
    gSkyIblUploaded = (enabled != 0);
    gSkyEnvTexId = envTexId;
    gSkyBandCount = std::max(1.0f, bandCount);
    std::memset(gSkySH, 0, sizeof(gSkySH));
    if (sh27) {
        for (int i = 0; i < 9; ++i) {
            gSkySH[i * 4 + 0] = sh27[i * 3 + 0];
            gSkySH[i * 4 + 1] = sh27[i * 3 + 1];
            gSkySH[i * 4 + 2] = sh27[i * 3 + 2];
            gSkySH[i * 4 + 3] = 0.0f;
        }
    }
}

extern "C" __declspec(dllexport) int rp_toon_pbr_light_count() {
    updatePbrLightsAndSky();
    return gPbrLightCount;
}

extern "C" __declspec(dllexport) void rp_toon_set_rtx_enabled(int enabled) {
    gRtxAsync.waitIdle();
    gRtxAsync.discardCompleted();
    gRtxGlValid = false;
    gRtxEnabled = (enabled != 0);
    gRtxEngine.resetAccumulation();
}

extern "C" __declspec(dllexport) int rp_toon_get_rtx_enabled() {
    return gRtxEnabled ? 1 : 0;
}

extern "C" __declspec(dllexport) void rp_toon_set_rtx_selection_highlight(int enabled) {
    gRtxSelectionHighlight = (enabled != 0);
}

extern "C" __declspec(dllexport) int rp_toon_get_rtx_selection_highlight() {
    return gRtxSelectionHighlight ? 1 : 0;
}

extern "C" __declspec(dllexport) void rp_toon_set_rtx_sky_env(int w, int h, const float* rgba32f) {
    if (w <= 0 || h <= 0 || !rgba32f) {
        gRtxSkyW = 0;
        gRtxSkyH = 0;
        gRtxSkyRgba.clear();
        gRtxSkyDirty = false;
        return;
    }
    gRtxSkyW = w;
    gRtxSkyH = h;
    gRtxSkyRgba.assign(rgba32f, rgba32f + static_cast<size_t>(w) * static_cast<size_t>(h) * 4u);
    gRtxSkyDirty = true;
}

extern "C" __declspec(dllexport) void rp_toon_set_rtx_settings(
    int sppInteractive,
    int sppIdle,
    int targetSamples,
    int batchSpp,
    int maxBounces,
    int enableDenoise,
    int onlyArnoldPrimary
) {
    if (sppInteractive > 0) gRtxSppInteractive = static_cast<uint32_t>(sppInteractive);
    if (sppIdle > 0) gRtxSppIdle = static_cast<uint32_t>(sppIdle);
    if (targetSamples > 0) gRtxTargetSamples = static_cast<uint32_t>(targetSamples);
    if (batchSpp > 0) gRtxBatchSpp = static_cast<uint32_t>(batchSpp);
    if (maxBounces > 0) gRtxMaxBounces = static_cast<uint32_t>(maxBounces);
    gRtxDenoise = (enableDenoise != 0);
    gRtxOnlyArnoldPrimary = (onlyArnoldPrimary != 0);
    gRtxAsync.waitIdle();
    gRtxAsync.discardCompleted();
    gRtxEngine.resetAccumulation();
}

extern "C" __declspec(dllexport) int rp_toon_rtx_available() {
    return gRtxEngine.isAvailable() ? 1 : 0;
}

extern "C" __declspec(dllexport) void rp_toon_set_rtx_denoise_mode(int mode) {
    uint32_t m = (mode <= 0) ? 0u : static_cast<uint32_t>(std::min(mode, 3));
    if (gRtxDenoiseMode != m || gRtxDenoise != (m != 0u)) {
        gRtxAsync.waitIdle();
        gRtxAsync.discardCompleted();
        gRtxDenoiseMode = m;
        gRtxDenoise = (m != 0u);
        gRtxEngine.resetAccumulation();
    }
}

extern "C" __declspec(dllexport) int rp_toon_get_rtx_denoise_mode() {
    return gRtxDenoise ? static_cast<int>(gRtxDenoiseMode) : 0;
}

// Returns OIDN status: 0=not found, -1=DLL found (RTX not initialized yet), 1=CPU active, 2=SYCL, 3=CUDA GPU, 4=HIP
extern "C" __declspec(dllexport) int rp_toon_rtx_oidn_status() {
    if (gRtxEngine.isAvailable()) {
        return gRtxEngine.oidnDeviceType();
    }
    std::string hintDir;
    if (!gShaderPath.empty()) {
        size_t p = gShaderPath.find_last_of("\\/");
        if (p != std::string::npos) hintDir = gShaderPath.substr(0, p);
    }
    return reatoon_rtx::RtxEngine::probeOidnInstalled(hintDir) ? -1 : 0;
}

extern "C" __declspec(dllexport) void rp_toon_set_rtx_upscaler(int provider) {
    const uint32_t value = (provider == 1 || provider == 2) ? static_cast<uint32_t>(provider) : 0u;
    if (value == gRtxUpscaler) return;
    gRtxAsync.waitIdle();
    gRtxAsync.discardCompleted();
    clearFgPlaybackState();
    gRtxUpscaler = value;
    gRtxGlValid = false;
    gRtxEngine.resetAccumulation();
}

extern "C" __declspec(dllexport) int rp_toon_rtx_upscaler_status() {
    if (!gRtxEngine.isAvailable() || gRtxDlssMode == 0u) return 0;
    return gRtxEngine.upscalerStatus(gRtxUpscaler);
}

extern "C" __declspec(dllexport) const char* rp_toon_rtx_upscaler_info() {
    if (!gRtxEngine.isAvailable()) return "Waiting for RTX initialization";
    if (gRtxUpscaler == 0u) return gRtxEngine.dlssStatusString().c_str();
    return gRtxEngine.altUpscalerInfo().c_str();
}

extern "C" __declspec(dllexport) uint64_t rp_toon_rtx_fsr_fg_presented() {
    return gFsrFgPresented;
}

extern "C" __declspec(dllexport) void rp_toon_set_rtx_dlss_mode(int mode) {
    uint32_t m = (mode <= 0) ? 0u : static_cast<uint32_t>(std::min(mode, 5));
    if (gRtxDlssMode != m) {
        gRtxAsync.waitIdle();
        gRtxAsync.discardCompleted();
        gRtxDlssMode = m;
        gRtxEngine.resetAccumulation();
    }
}

extern "C" __declspec(dllexport) int rp_toon_get_rtx_dlss_mode() {
    return static_cast<int>(gRtxDlssMode);
}

extern "C" __declspec(dllexport) void rp_toon_set_rtx_vol_fog(
    int mode, float density, float aniso, float atten,
    float r, float g, float b, float maxDist, int samples
) {
    gRtxVolFogUiMode = std::clamp(mode, 0, 2);
    gRtxVolFogDensity = std::max(density, 0.0f);
    gRtxVolFogAniso = std::clamp(aniso, -0.95f, 0.95f);
    gRtxVolFogAtten = std::max(atten, 0.0f);
    gRtxVolFogColor[0] = std::max(r, 0.0f);
    gRtxVolFogColor[1] = std::max(g, 0.0f);
    gRtxVolFogColor[2] = std::max(b, 0.0f);
    gRtxVolFogMaxDist = std::clamp(maxDist, 5.0f, 10000.0f);
    gRtxVolFogSamples = static_cast<uint32_t>(std::clamp(samples, 1, 12));
    gRtxEngine.resetAccumulation();
}

// Returns live volumetric fog status: 0=Off, 1=Arnold aiAtmosphereVolume, 2=Arnold aiFog, 3=ReaPencil Override
extern "C" __declspec(dllexport) int rp_toon_get_rtx_vol_fog_active() {
    return gVolFogResolved.statusCode;
}

// Returns DLSS status: 1=active & supported, -1=DLL found (RTX not initialized yet), 0=unavailable
extern "C" __declspec(dllexport) int rp_toon_rtx_dlss_status() {
    if (gRtxEngine.isAvailable()) {
        return gRtxEngine.isDlssAvailable() ? 1 : 0;
    }
    std::string hintDir;
    if (!gShaderPath.empty()) {
        size_t p = gShaderPath.find_last_of("\\/");
        if (p != std::string::npos) hintDir = gShaderPath.substr(0, p);
    }
    return reatoon_rtx::RtxEngine::probeDlssInstalled(hintDir) ? -1 : 0;
}

extern "C" __declspec(dllexport) const char* rp_toon_rtx_dlss_info() {
    return gRtxEngine.dlssStatusString().c_str();
}

// Returns DLSS Ray Reconstruction status: 1=active & supported, -1=DLL found (RTX not initialized yet), 0=unavailable
extern "C" __declspec(dllexport) int rp_toon_rtx_dlss_rr_status() {
    if (gRtxEngine.isAvailable()) {
        return gRtxEngine.isDlssRrAvailable() ? 1 : 0;
    }
    std::string hintDir;
    if (!gShaderPath.empty()) {
        size_t p = gShaderPath.find_last_of("\\/");
        if (p != std::string::npos) hintDir = gShaderPath.substr(0, p);
    }
    return reatoon_rtx::RtxEngine::probeDlssRrInstalled(hintDir) ? -1 : 0;
}

extern "C" __declspec(dllexport) void rp_toon_set_rtx_dlss_fg_mode(int mode) {
    uint32_t m = (mode <= 0) ? 0u : static_cast<uint32_t>(std::min(mode, 6));
    if (gRtxDlssFgMode != m) {
        gRtxAsync.waitIdle();
        flushFgInteropHoldIfNeeded();
        gRtxDlssFgMode = m;
        gRtxFgBurst.clear();
        gRtxFgPresentingSubFrame = false;
        gRtxFgAutoCandidateFrames = 0u;
        gRtxEngine.resetFrameGen();
        if (m == 0u) {
            gRtxDlssFgActiveMult = 1u;
        }
    }
}

extern "C" __declspec(dllexport) int rp_toon_get_rtx_dlss_fg_mode() {
    return static_cast<int>(gRtxDlssFgMode);
}

// Returns DLSS Frame Generation status:
//   1  = active & supported (RTX initialized)
//  -1  = nvngx_dlssg.dll found & RTX 40/50 hardware detected (RTX not initialized yet)
//  -2  = RTX 40/50 hardware detected, nvngx_dlssg.dll missing (RTX not initialized yet)
//   0  = unsupported / unavailable
extern "C" __declspec(dllexport) int rp_toon_rtx_dlss_fg_status() {
    if (gRtxEngine.isAvailable()) {
        return gRtxEngine.isDlssFgAvailable() ? 1 : 0;
    }
    const auto gpu = reatoon_rtx::RtxEngine::probeGpuInfo();
    if (gpu.dlssFgHwMaxMult < 2) return 0;
    std::string hintDir;
    if (!gShaderPath.empty()) {
        size_t p = gShaderPath.find_last_of("\\/");
        if (p != std::string::npos) hintDir = gShaderPath.substr(0, p);
    }
    return reatoon_rtx::RtxEngine::probeDlssFgInstalled(hintDir) ? -1 : -2;
}

extern "C" __declspec(dllexport) int rp_toon_rtx_dlss_fg_max_mult() {
    if (gRtxEngine.isAvailable()) {
        if (gRtxEngine.isDlssFgAvailable()) {
            return gRtxEngine.dlssFgMaxMultiplier();
        }
        return std::max(1, gRtxEngine.gpuInfo().dlssFgHwMaxMult);
    }
    return std::max(1, reatoon_rtx::RtxEngine::probeGpuInfo().dlssFgHwMaxMult);
}

extern "C" __declspec(dllexport) int rp_toon_rtx_dlss_fg_active_mult() {
    return static_cast<int>(gRtxDlssFgActiveMult);
}

extern "C" __declspec(dllexport) const char* rp_toon_rtx_dlss_fg_info() {
    if (gRtxEngine.isAvailable()) {
        return gRtxEngine.dlssFgStatusString().c_str();
    }
    const auto gpu = reatoon_rtx::RtxEngine::probeGpuInfo();
    std::string hintDir;
    if (!gShaderPath.empty()) {
        size_t p = gShaderPath.find_last_of("\\/");
        if (p != std::string::npos) hintDir = gShaderPath.substr(0, p);
    }
    const bool dllFound = reatoon_rtx::RtxEngine::probeDlssFgInstalled(hintDir);
    if (gpu.dlssFgHwMaxMult < 2) {
        gRtxDlssFgCachedInfo = gpu.name.empty()
            ? "Requires NVIDIA RTX 40 Series or newer"
            : ("Requires NVIDIA RTX 40 Series or newer (detected: " + gpu.name + ")");
    } else if (!dllFound) {
        gRtxDlssFgCachedInfo = "nvngx_dlssg.dll not found (place in plug-ins/2025/)";
    } else {
        gRtxDlssFgCachedInfo = "nvngx_dlssg.dll detected on " + gpu.name + " (activates during RTX playback)";
    }
    return gRtxDlssFgCachedInfo.c_str();
}

extern "C" __declspec(dllexport) const char* rp_toon_rtx_gpu_name() {
    if (gRtxEngine.isAvailable() && !gRtxEngine.gpuInfo().name.empty()) {
        return gRtxEngine.gpuInfo().name.c_str();
    }
    gRtxGpuCachedName = reatoon_rtx::RtxEngine::probeGpuInfo().name;
    return gRtxGpuCachedName.c_str();
}

extern "C" __declspec(dllexport) int rp_toon_rtx_gpu_series() {
    if (gRtxEngine.isAvailable() && !gRtxEngine.gpuInfo().name.empty()) {
        return gRtxEngine.gpuInfo().rtxSeries;
    }
    return reatoon_rtx::RtxEngine::probeGpuInfo().rtxSeries;
}

extern "C" __declspec(dllexport) void rp_toon_rtx_proxy_begin() {
    gRtxPendingProxyAssets.clear();
    gRtxPendingProxyNodes.clear();
}

extern "C" __declspec(dllexport) void rp_toon_clear_light_gobos() {
    if (!gLightGoboMap.empty()) {
        gLightGoboMap.clear();
        ++gMaterialRevision;
    }
}

extern "C" __declspec(dllexport) void rp_toon_set_light_gobo(const char* lightFullPath, int texId, float density) {
    if (!lightFullPath || !lightFullPath[0] || texId < 0) return;
    gLightGoboMap[lightFullPath] = { texId, std::clamp(density, 0.0f, 1.0f) };
    ++gMaterialRevision;
}

extern "C" __declspec(dllexport) int rp_toon_rtx_proxy_reuse_asset(const char* assetKey) {
    if (!assetKey || !assetKey[0]) return 0;
    std::string k(assetKey);
    if (gRtxPendingProxyAssets.find(k) != gRtxPendingProxyAssets.end()) return 1;
    auto it = gRtxActiveProxyAssets.find(k);
    if (it == gRtxActiveProxyAssets.end() || it->second.geom.vertices.empty()) return 0;
    gRtxPendingProxyAssets[k] = std::move(it->second);
    return 1;
}

extern "C" __declspec(dllexport) void rp_toon_rtx_proxy_add_asset(
    const char* assetKey,
    int numVerts,
    const float* verts10f,
    int numOpIdx,
    const uint32_t* opIdx,
    const uint32_t* opTriMat,
    int numNoIdx,
    const uint32_t* noIdx,
    const uint32_t* noTriMat,
    int numMats,
    const void* mats160
) {
    if (!assetKey || !assetKey[0] || numVerts <= 0 || !verts10f) return;
    RtxProxyAssetData data;
    data.key = assetKey;
    const size_t nv = static_cast<size_t>(numVerts);
    data.geom.vertices.resize(nv);
    reatoon_rtx::RtxVertex* dstV = data.geom.vertices.data();
    for (size_t i = 0; i < nv; ++i) {
        const float* s = verts10f + i * 10u;
        reatoon_rtx::RtxVertex& rv = dstV[i];
        rv.pos[0] = s[0]; rv.pos[1] = s[1]; rv.pos[2] = s[2];
        rv.setNormal(s[3], s[4], s[5]);
        rv.uv[0] = s[6]; rv.uv[1] = s[7];
        rv.setUv1(s[8], s[9]);
    }
    if (numOpIdx >= 3 && opIdx && opTriMat) {
        data.geom.opaqueIndices.assign(opIdx, opIdx + static_cast<size_t>(numOpIdx));
        data.geom.opaqueTriMats.assign(opTriMat, opTriMat + static_cast<size_t>(numOpIdx / 3));
    }
    if (numNoIdx >= 3 && noIdx && noTriMat) {
        data.geom.nonOpaqueIndices.assign(noIdx, noIdx + static_cast<size_t>(numNoIdx));
        data.geom.nonOpaqueTriMats.assign(noTriMat, noTriMat + static_cast<size_t>(numNoIdx / 3));
    }
    if (numMats > 0 && mats160) {
        data.materials.resize(static_cast<size_t>(numMats));
        std::memcpy(data.materials.data(), mats160, static_cast<size_t>(numMats) * sizeof(reatoon_rtx::RtxMaterial));
    } else {
        reatoon_rtx::RtxMaterial def = {};
        def.baseColor[0] = def.baseColor[1] = def.baseColor[2] = 0.65f;
        def.baseWeight = 0.85f;
        def.specIOR = 1.5f;
        def.opacity = 1.0f;
        def.baseTexIdx = def.pbrTexIdx = def.opacityTexIdx = def.normalTexIdx = def.emissionTexIdx = def.detailTexIdx = def.sssTexIdx = def.transTexIdx = def.coatTexIdx = def.transProjLayer = -1;
        def.transColor[0] = def.transColor[1] = def.transColor[2] = 1.0f;
        def.sssColor[0] = def.sssColor[1] = def.sssColor[2] = 1.0f;
        def.sssRadius[0] = def.sssRadius[1] = def.sssRadius[2] = 1.0f;
        def.sssScale = 1.0f;
        def.sssType = 1u;
        def.flags = 2u;
        data.materials.push_back(def);
    }
    gRtxPendingProxyAssets[data.key] = std::move(data);
}

extern "C" __declspec(dllexport) void rp_toon_rtx_proxy_add_node(
    const char* dagPathStr,
    const char* assetKey,
    const char* overrideSgName,
    int forceOverrideShader
) {
    if (!dagPathStr || !dagPathStr[0] || !assetKey || !assetKey[0]) return;
    MSelectionList sel;
    if (!sel.add(utf8ToMString(dagPathStr)) || sel.length() == 0) return;
    MDagPath dp;
    if (!sel.getDagPath(0, dp) || !dp.isValid()) return;
    RtxProxyNodeRecord rec;
    rec.dagPathStr = dagPathStr;
    rec.dagPath = dp;
    rec.dagKey = dagPathKey(dp);
    rec.assetKey = assetKey;
    rec.overrideSgName = overrideSgName ? overrideSgName : "";
    rec.forceOverrideShader = (forceOverrideShader != 0);
    gRtxPendingProxyNodes.push_back(std::move(rec));
}

extern "C" __declspec(dllexport) void rp_toon_rtx_proxy_end() {
    const bool bothEmpty = gRtxActiveProxyAssets.empty() && gRtxPendingProxyAssets.empty()
                        && gRtxActiveProxyNodes.empty() && gRtxPendingProxyNodes.empty();
    gRtxActiveProxyAssets = std::move(gRtxPendingProxyAssets);
    gRtxActiveProxyNodes = std::move(gRtxPendingProxyNodes);
    gRtxProxyNodeByDagKey.clear();
    for (size_t i = 0; i < gRtxActiveProxyNodes.size(); ++i) {
        gRtxProxyNodeByDagKey[gRtxActiveProxyNodes[i].dagKey] = i;
    }
    if (!bothEmpty) {
        ++gRtxProxyRevision;
    }
}

extern "C" __declspec(dllexport) const char* rp_toon_rtx_oidn_info() {
    return gRtxEngine.oidnStatusString().c_str();
}

extern "C" __declspec(dllexport) unsigned rp_toon_rtx_samples() {
    return gRtxEngine.sampleCount();
}

extern "C" __declspec(dllexport) const char* rp_toon_rtx_last_error() {
    return gRtxEngine.lastError().c_str();
}

extern "C" __declspec(dllexport) const char* rp_toon_rtx_perf() {
    return gRtxPerfLog.c_str();
}

extern "C" __declspec(dllexport) void rp_toon_rtx_reset() {
    if (isPlaybackActive()) {
        gRtxEngine.resetSamplesOnly();
        return;
    }
    gRtxAsync.waitIdle();
    gRtxAsync.discardCompleted();
    gRtxFgBurst.clear();
    gRtxFgPresentingSubFrame = false;
    gRtxHasUploadFailure = false;
    gRtxGlValid = false;
    gRtxEngine.resetAccumulation();
}

extern "C" __declspec(dllexport) void rp_toon_rtx_reset_samples() {
    gRtxEngine.resetSamplesOnly();
}

extern "C" __declspec(dllexport) void rp_toon_rtx_fg_on_playback_stop() {
    clearFgPlaybackState();
}

extern "C" __declspec(dllexport) int rp_toon_rtx_fg_has_pending() {
    return gRtxFgBurst.hasPending() ? 1 : 0;
}

extern "C" __declspec(dllexport) int rp_toon_rtx_fg_due() {
    if (!isPlaybackActive() || !gRtxFgBurst.hasPending()) return 0;
    if (!gRtxFgBurst.hasNextPresentTime) return 1;
    return (std::chrono::steady_clock::now() >= gRtxFgBurst.nextPresentTime) ? 1 : 0;
}

extern "C" __declspec(dllexport) int rp_toon_rtx_fg_next_delay_ms() {
    if (!isPlaybackActive() || !gRtxFgBurst.hasPending()) return -1;
    if (!gRtxFgBurst.hasNextPresentTime) return 0;
    double rem = std::chrono::duration<double, std::milli>(
        gRtxFgBurst.nextPresentTime - std::chrono::steady_clock::now()
    ).count();
    return (rem <= 0.0) ? 0 : static_cast<int>(std::ceil(rem));
}

extern "C" __declspec(dllexport) const char* rp_toon_rtx_fg_stats() {
    static std::string sFgStats;
    char buf[256];
    std::snprintf(
        buf, sizeof(buf),
        "gen=%u presented=%u dropped=%u pending=%u mult=%u step=%.1fms diag=[%s]",
        gRtxFgGeneratedTotal,
        gRtxFgPresentedSubFrames,
        gRtxFgDroppedSubFrames,
        gRtxFgBurst.hasPending() ? static_cast<unsigned>(gRtxFgBurst.frames.size() - gRtxFgBurst.nextIndex) : 0u,
        gRtxDlssFgActiveMult,
        gRtxFgBurst.subIntervalMs,
        gRtxEngine.dlssFgLastDiag().c_str()
    );
    sFgStats = buf;
    return sFgStats.c_str();
}

extern "C" __declspec(dllexport) void rp_toon_set_rtx_dynamic_res(int enabled) {
    gRtxDynamicResEnabled = (enabled != 0);
}

extern "C" __declspec(dllexport) int rp_toon_get_rtx_dynamic_res() {
    return gRtxDynamicResEnabled ? 1 : 0;
}

extern "C" __declspec(dllexport) void rp_toon_set_rtx_smooth_mesh(int enabled) {
    bool flag = (enabled != 0);
    if (gRtxSmoothMeshEnabled != flag) {
        gRtxAsync.waitIdle();
        gRtxAsync.discardCompleted();
        gRtxSmoothMeshEnabled = flag;
        gRtxHasBaseLayout = false;
        gRtxUploadedVisHash = 0ull;
        gRtxEngine.resetAccumulation();
    }
}

extern "C" __declspec(dllexport) int rp_toon_get_rtx_smooth_mesh() {
    return gRtxSmoothMeshEnabled ? 1 : 0;
}

extern "C" __declspec(dllexport) void rp_toon_set_rtx_orbit_boost(int mode) {
    uint32_t m = (mode < 0) ? 0u : ((mode > 2) ? 2u : static_cast<uint32_t>(mode));
    if (gRtxOrbitBoostMode != m) {
        gRtxAsync.waitIdle();
        gRtxAsync.discardCompleted();
        gRtxOrbitBoostMode = m;
        gRtxEngine.resetAccumulation();
    }
}

extern "C" __declspec(dllexport) int rp_toon_get_rtx_orbit_boost() {
    return static_cast<int>(gRtxOrbitBoostMode);
}

extern "C" __declspec(dllexport) double rp_toon_rtx_last_render_ms() {
    return gRtxLastSyncRenderMs;
}

extern "C" __declspec(dllexport) void rp_toon_debug_force_interaction(int mode) {
    gRtxForceInteractionMode = (mode < 0) ? -1 : (mode != 0 ? 1 : 0);
}

extern "C" __declspec(dllexport) void rp_toon_debug_force_playback(int mode) {
    gRtxForcePlaybackMode = (mode < 0) ? -1 : (mode != 0 ? 1 : 0);
    if (gRtxForcePlaybackMode == 0) {
        clearFgPlaybackState();
    }
}

extern "C" __declspec(dllexport) int rp_toon_rtx_has_async_ready() {
    return gRtxAsync.hasCompleted() ? 1 : 0;
}

extern "C" __declspec(dllexport) int rp_toon_rtx_last_reprojected() {
    return gRtxLastFrameReprojected ? 1 : 0;
}

extern "C" __declspec(dllexport) void rp_toon_set_rtx_imager_params(
    int enabled,
    float exposureMul,
    float saturation,
    float contrast,
    float contrastPivot,
    const float* lut256x3
) {
    gRtxImagerEnabled = (enabled != 0);
    gRtxImagerExposureMul = (exposureMul > 0.0f && std::isfinite(exposureMul)) ? exposureMul : 1.0f;
    gRtxImagerSat = std::isfinite(saturation) ? std::max(0.0f, saturation) : 1.0f;
    gRtxImagerContrast = std::isfinite(contrast) ? std::max(0.01f, contrast) : 1.0f;
    gRtxImagerPivot = (contrastPivot > 1e-4f && std::isfinite(contrastPivot)) ? contrastPivot : 0.18f;
    if (lut256x3) {
        std::memcpy(gRtxImagerLut, lut256x3, sizeof(gRtxImagerLut));
    } else {
        for (int i = 0; i < 256; ++i) {
            float t = static_cast<float>(i) / 255.0f;
            gRtxImagerLut[i * 3 + 0] = t;
            gRtxImagerLut[i * 3 + 1] = t;
            gRtxImagerLut[i * 3 + 2] = t;
        }
    }
    gRtxImagerLutDirty = true;
}

extern "C" __declspec(dllexport) void rp_toon_set_lights_off_mode(int mode) {
    gLightsOffMode = (mode != 0) ? 1 : 0;
}

extern "C" __declspec(dllexport) int rp_toon_get_lights_off_mode() {
    return gLightsOffMode;
}

extern "C" __declspec(dllexport) void rp_toon_set_lines_before_effects(int enabled) {
    bool next = (enabled != 0);
    if (gLinesBeforeEffects != next) {
        gLinesBeforeEffects = next;
        gOverlayCacheRev = 0;
        gPencilLineHelpersRev = 0;
    }
}

extern "C" __declspec(dllexport) int rp_toon_get_lines_before_effects() {
    return gLinesBeforeEffects ? 1 : 0;
}

extern "C" __declspec(dllexport) int rp_toon_is_panel_suspended(const char* panelName) {
    if (!panelName || !panelName[0]) return 0;
    return (gSuspendedReaPencilPanels.find(panelName) != gSuspendedReaPencilPanels.end()) ? 1 : 0;
}

extern "C" __declspec(dllexport) int rp_toon_rtx_active() {
    return gRtxActiveThisFrame ? 1 : 0;
}

extern "C" __declspec(dllexport) int rp_toon_rtx_needs_refine() {
    if (!gRtxActiveThisFrame || !gRtxEngine.isAvailable() || isPlaybackActive()) return 0;
    return (gInInteractionThisFrame || gRtxLastFrameHalfRes || gRtxLastFrameReprojected ||
            gRtxAsync.isBusy() || gRtxAsync.hasCompleted() ||
            gRtxEngine.sampleCount() < gRtxTargetSamples) ? 1 : 0;
}

// Fast native C++ Radiance .hdr (32-bit RLE RGBE) loader + box-downsample to 1024x512 RGBA32F (~15 ms vs ~3.5s in Python!)
extern "C" __declspec(dllexport) int rp_toon_load_rtx_sky_hdr(const char* utf8Path, const float* colorMat9) {
    if (!utf8Path || !utf8Path[0]) return 0;
    int wlen = MultiByteToWideChar(CP_UTF8, 0, utf8Path, -1, nullptr, 0);
    if (wlen <= 0) return 0;
    std::wstring wpath(static_cast<size_t>(wlen), L'\0');
    MultiByteToWideChar(CP_UTF8, 0, utf8Path, -1, &wpath[0], wlen);
    std::ifstream ifs(wpath, std::ios::binary | std::ios::ate);
    if (!ifs.is_open()) return 0;
    std::streamsize sz = ifs.tellg();
    if (sz <= 16) return 0;
    ifs.seekg(0, std::ios::beg);
    std::vector<uint8_t> buf(static_cast<size_t>(sz));
    if (!ifs.read(reinterpret_cast<char*>(buf.data()), sz)) return 0;

    // Parse Radiance header
    size_t pos = 0;
    auto readLine = [&]() -> std::string {
        size_t start = pos;
        while (pos < buf.size() && buf[pos] != '\n') ++pos;
        size_t end = pos;
        if (end > start && buf[end - 1] == '\r') --end;
        if (pos < buf.size()) ++pos;
        return std::string(reinterpret_cast<const char*>(buf.data() + start), end - start);
    };
    while (pos < buf.size()) {
        std::string line = readLine();
        if (line.empty()) break;
    }
    std::string resLine = readLine();
    int h = 0, w = 0;
    char s1[16] = {}, s2[16] = {};
    if (std::sscanf(resLine.c_str(), "%15s %d %15s %d", s1, &h, s2, &w) != 4 || w <= 0 || h <= 0 || w > 16384 || h > 8192) {
        return 0;
    }

    // Precompute RGBE exponent scale LUT
    float expLut[256];
    expLut[0] = 0.0f;
    for (int e = 1; e < 256; ++e) {
        expLut[e] = std::ldexp(1.0f, e - 136);
    }

    // Target downsampled size (max 1024x512)
    int tw = std::min(w, 1024);
    int th = std::min(h, 512);
    std::vector<float> accum(static_cast<size_t>(tw) * th * 4u, 0.0f);
    std::vector<uint32_t> counts(static_cast<size_t>(tw) * th, 0u);
    std::vector<uint8_t> scan(static_cast<size_t>(w) * 4u);

    const bool hasMat = (colorMat9 != nullptr);
    for (int y = 0; y < h; ++y) {
        if (pos + 4 <= buf.size() && buf[pos] == 2 && buf[pos + 1] == 2 && (((buf[pos + 2] << 8) | buf[pos + 3]) == w)) {
            pos += 4;
            for (int c = 0; c < 4; ++c) {
                int x = 0;
                while (x < w && pos < buf.size()) {
                    uint8_t code = buf[pos++];
                    if (code > 128) {
                        int run = code - 128;
                        if (pos >= buf.size()) break;
                        uint8_t val = buf[pos++];
                        int endX = std::min(w, x + run);
                        for (; x < endX; ++x) scan[static_cast<size_t>(x) * 4u + c] = val;
                    } else {
                        int cnt = code;
                        int endX = std::min(w, x + cnt);
                        for (; x < endX && pos < buf.size(); ++x) scan[static_cast<size_t>(x) * 4u + c] = buf[pos++];
                    }
                }
            }
        } else {
            size_t rowBytes = static_cast<size_t>(w) * 4u;
            if (pos + rowBytes > buf.size()) return 0;
            std::memcpy(scan.data(), buf.data() + pos, rowBytes);
            pos += rowBytes;
        }

        int dy = (y * th) / h;
        size_t dstRow = static_cast<size_t>(dy) * static_cast<size_t>(tw);
        for (int x = 0; x < w; ++x) {
            const uint8_t* p = &scan[static_cast<size_t>(x) * 4u];
            float sc = expLut[p[3]];
            float r = p[0] * sc;
            float g = p[1] * sc;
            float b = p[2] * sc;
            if (hasMat) {
                float nr = colorMat9[0] * r + colorMat9[1] * g + colorMat9[2] * b;
                float ng = colorMat9[3] * r + colorMat9[4] * g + colorMat9[5] * b;
                float nb = colorMat9[6] * r + colorMat9[7] * g + colorMat9[8] * b;
                r = nr; g = ng; b = nb;
            }
            int dx = (x * tw) / w;
            size_t di = dstRow + static_cast<size_t>(dx);
            accum[di * 4u + 0u] += std::max(r, 0.0f);
            accum[di * 4u + 1u] += std::max(g, 0.0f);
            accum[di * 4u + 2u] += std::max(b, 0.0f);
            counts[di] += 1u;
        }
    }

    size_t nDst = static_cast<size_t>(tw) * static_cast<size_t>(th);
    for (size_t i = 0; i < nDst; ++i) {
        float inv = (counts[i] > 0u) ? (1.0f / static_cast<float>(counts[i])) : 0.0f;
        accum[i * 4u + 0u] *= inv;
        accum[i * 4u + 1u] *= inv;
        accum[i * 4u + 2u] *= inv;
        accum[i * 4u + 3u] = 1.0f;
    }

    gRtxSkyW = tw;
    gRtxSkyH = th;
    gRtxSkyRgba = std::move(accum);
    gRtxSkyDirty = true;
    gSkyIblUploaded = true;
    return 1;
}

extern "C" __declspec(dllexport) void rp_toon_end() {
    ++gBucketRevision;
    ++gSceneGeomGeneration;
    for (int s = 0; s < kMaxShadowSlots; ++s) gShadowSlots[s].valid = false;
    gSkyVisValid = false;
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

    MShaderInstance* clayInst = mgr->getEffectsFileShader(mpath, "DarkGrayClay", nullptr, 0, false);
    if (!clayInst) {
        MString err = MShaderManager::getLastError();
        MString src = MShaderManager::getLastErrorSource(true, true, 2);
        gLastError = std::string("DarkGrayClay: ") + err.asChar() + "\n" + src.asChar();
        return -4;
    }
    mgr->releaseShader(clayInst);

    MShaderInstance* defInst = mgr->getEffectsFileShader(mpath, "DefaultGrayClay", nullptr, 0, false);
    if (!defInst) {
        MString err = MShaderManager::getLastError();
        MString src = MShaderManager::getLastErrorSource(true, true, 2);
        gLastError = std::string("DefaultGrayClay: ") + err.asChar() + "\n" + src.asChar();
        return -5;
    }
    mgr->releaseShader(defInst);
    gLastError.clear();
    return 1;
}

extern "C" __declspec(dllexport) void rp_toon_resample_place2d(
    const float* src, int srcW, int srcH,
    float* dst, int outW, int outH,
    float ru, float rv, float ou, float ov,
    float rotDeg, float rotFDeg, int wu, int wv) {
    if (!src || !dst || srcW <= 0 || srcH <= 0 || outW <= 0 || outH <= 0) return;

    // Anti-aliased separable O(1) sliding-window box prefilter whenever repeatUV downscales the source
    // (prevents high-repeat grout/tile lines like repeatUV=(7,16) from aliasing away on power-of-2 grids!).
    std::vector<float> filteredSrc;
    const float footX = (static_cast<float>(srcW) * std::fabs(ru)) / static_cast<float>(outW);
    const float footY = (static_cast<float>(srcH) * std::fabs(rv)) / static_cast<float>(outH);
    const int kw = (footX > 1.25f) ? std::clamp(static_cast<int>(std::round(footX)), 2, std::min(srcW, 33)) : 1;
    const int kh = (footY > 1.25f) ? std::clamp(static_cast<int>(std::round(footY)), 2, std::min(srcH, 33)) : 1;
    if (kw > 1 || kh > 1) {
        const size_t nPix = static_cast<size_t>(srcW) * static_cast<size_t>(srcH) * 4u;
        std::vector<float> tmpX(nPix);
        const float* curIn = src;
        if (kw > 1) {
            const int halfL = kw / 2;
            const int halfR = kw - 1 - halfL;
            const float invKw = 1.0f / static_cast<float>(kw);
            auto idxX = [srcW, wu](int x) -> int {
                if (wu) {
                    int m = x % srcW;
                    return (m < 0) ? (m + srcW) : m;
                }
                return std::clamp(x, 0, srcW - 1);
            };
            auto runRowsX = [&](int y0, int y1) {
                for (int y = y0; y < y1; ++y) {
                    const float* sRow = curIn + static_cast<size_t>(y) * static_cast<size_t>(srcW) * 4u;
                    float* dRow = tmpX.data() + static_cast<size_t>(y) * static_cast<size_t>(srcW) * 4u;
                    double acc[4] = {0.0, 0.0, 0.0, 0.0};
                    for (int k = -halfL; k <= halfR; ++k) {
                        const float* p = sRow + static_cast<size_t>(idxX(k)) * 4u;
                        acc[0] += p[0]; acc[1] += p[1]; acc[2] += p[2]; acc[3] += p[3];
                    }
                    for (int x = 0; x < srcW; ++x) {
                        dRow[x * 4 + 0] = static_cast<float>(acc[0] * invKw);
                        dRow[x * 4 + 1] = static_cast<float>(acc[1] * invKw);
                        dRow[x * 4 + 2] = static_cast<float>(acc[2] * invKw);
                        dRow[x * 4 + 3] = static_cast<float>(acc[3] * invKw);
                        const float* pOut = sRow + static_cast<size_t>(idxX(x - halfL)) * 4u;
                        const float* pIn  = sRow + static_cast<size_t>(idxX(x + halfR + 1)) * 4u;
                        acc[0] += pIn[0] - pOut[0];
                        acc[1] += pIn[1] - pOut[1];
                        acc[2] += pIn[2] - pOut[2];
                        acc[3] += pIn[3] - pOut[3];
                    }
                }
            };
            if (static_cast<size_t>(srcW) * static_cast<size_t>(srcH) >= 65536u && srcH >= 32) {
                constexpr int kBand = 32;
                const uint32_t nBands = static_cast<uint32_t>((srcH + kBand - 1) / kBand);
                gWorkerPool.parallelFor(nBands, [&](uint32_t bi) {
                    const int y0 = static_cast<int>(bi) * kBand;
                    runRowsX(y0, std::min(y0 + kBand, srcH));
                });
            } else {
                runRowsX(0, srcH);
            }
            curIn = tmpX.data();
        }
        if (kh > 1) {
            filteredSrc.resize(nPix);
            const int halfT = kh / 2;
            const int halfB = kh - 1 - halfT;
            const float invKh = 1.0f / static_cast<float>(kh);
            const size_t rowF = static_cast<size_t>(srcW) * 4u;
            auto idxY = [srcH, wv](int y) -> int {
                if (wv) {
                    int m = y % srcH;
                    return (m < 0) ? (m + srcH) : m;
                }
                return std::clamp(y, 0, srcH - 1);
            };
            std::vector<double> colAcc(rowF, 0.0);
            for (int k = -halfT; k <= halfB; ++k) {
                const float* sRow = curIn + static_cast<size_t>(idxY(k)) * rowF;
                for (size_t i = 0; i < rowF; ++i) colAcc[i] += sRow[i];
            }
            for (int y = 0; y < srcH; ++y) {
                float* dRow = filteredSrc.data() + static_cast<size_t>(y) * rowF;
                for (size_t i = 0; i < rowF; ++i) dRow[i] = static_cast<float>(colAcc[i] * invKh);
                const float* rOut = curIn + static_cast<size_t>(idxY(y - halfT)) * rowF;
                const float* rIn  = curIn + static_cast<size_t>(idxY(y + halfB + 1)) * rowF;
                for (size_t i = 0; i < rowF; ++i) colAcc[i] += rIn[i] - rOut[i];
            }
            src = filteredSrc.data();
        } else {
            filteredSrc = std::move(tmpX);
            src = filteredSrc.data();
        }
    }

    const float invW = 1.0f / static_cast<float>(outW);
    const float invH = 1.0f / static_cast<float>(outH);
    const float scaleX = static_cast<float>(srcW - 1);
    const float scaleY = static_cast<float>(srcH - 1);
    auto wrapClamp = [](float t, int wrap) -> float {
        if (wrap) {
            float r = t - std::floor(t);
            if (r >= 1.0f || r < 0.0f) r = 0.0f;
            return r;
        }
        return t < 0.0f ? 0.0f : (t > 0.999999f ? 0.999999f : t);
    };

    if (std::fabs(rotDeg) <= 1e-5f && std::fabs(rotFDeg) <= 1e-5f) {
        // Fast separable 1D path: zero trig, precompute X indices once (4 KB fits in L1!)
        std::vector<int> x0Arr(static_cast<size_t>(outW));
        std::vector<int> x1Arr(static_cast<size_t>(outW));
        std::vector<float> wxArr(static_cast<size_t>(outW));
        for (int x = 0; x < outW; ++x) {
            float u = wrapClamp(((static_cast<float>(x) + 0.5f) * invW) * ru + ou, wu);
            float fx = u * scaleX;
            int x0 = static_cast<int>(std::floor(fx));
            if (x0 < 0) x0 = 0;
            else if (x0 >= srcW) x0 = srcW - 1;
            x0Arr[x] = x0;
            x1Arr[x] = wu ? ((x0 + 1) % srcW) : std::min(x0 + 1, srcW - 1);
            wxArr[x] = fx - static_cast<float>(x0);
        }
        auto runSepBand = [&](int yStart, int yEnd) {
            for (int y = yStart; y < yEnd; ++y) {
                float v = wrapClamp(((static_cast<float>(y) + 0.5f) * invH) * rv + ov, wv);
                float fy = v * scaleY;
                int y0 = static_cast<int>(std::floor(fy));
                if (y0 < 0) y0 = 0;
                else if (y0 >= srcH) y0 = srcH - 1;
                int y1 = wv ? ((y0 + 1) % srcH) : std::min(y0 + 1, srcH - 1);
                float wy = fy - static_cast<float>(y0);
                float iwy = 1.0f - wy;
                const float* row0 = src + static_cast<size_t>(y0) * static_cast<size_t>(srcW) * 4u;
                const float* row1 = src + static_cast<size_t>(y1) * static_cast<size_t>(srcW) * 4u;
                float* outRow = dst + static_cast<size_t>(y) * static_cast<size_t>(outW) * 4u;
                for (int x = 0; x < outW; ++x) {
                    const float* c00 = row0 + static_cast<size_t>(x0Arr[x]) * 4u;
                    const float* c10 = row0 + static_cast<size_t>(x1Arr[x]) * 4u;
                    const float* c01 = row1 + static_cast<size_t>(x0Arr[x]) * 4u;
                    const float* c11 = row1 + static_cast<size_t>(x1Arr[x]) * 4u;
                    float wx = wxArr[x];
                    float iwx = 1.0f - wx;
                    float w00 = iwx * iwy;
                    float w10 = wx * iwy;
                    float w01 = iwx * wy;
                    float w11 = wx * wy;
                    float* d = outRow + static_cast<size_t>(x) * 4u;
                    d[0] = c00[0] * w00 + c10[0] * w10 + c01[0] * w01 + c11[0] * w11;
                    d[1] = c00[1] * w00 + c10[1] * w10 + c01[1] * w01 + c11[1] * w11;
                    d[2] = c00[2] * w00 + c10[2] * w10 + c01[2] * w01 + c11[2] * w11;
                    d[3] = c00[3] * w00 + c10[3] * w10 + c01[3] * w01 + c11[3] * w11;
                }
            }
        };
        if (static_cast<size_t>(outW) * static_cast<size_t>(outH) >= 65536u && outH >= 32) {
            constexpr int kBand = 32;
            const uint32_t nBands = static_cast<uint32_t>((outH + kBand - 1) / kBand);
            gWorkerPool.parallelFor(nBands, [&](uint32_t bi) {
                const int y0 = static_cast<int>(bi) * kBand;
                runSepBand(y0, std::min(y0 + kBand, outH));
            });
        } else {
            runSepBand(0, outH);
        }
        return;
    }

    const bool hasRotF = std::fabs(rotFDeg) > 1e-5f;
    const bool hasRot = std::fabs(rotDeg) > 1e-5f;
    const float kDeg2Rad = 3.14159265358979323846f / 180.0f;
    const float cf = hasRotF ? std::cos(rotFDeg * kDeg2Rad) : 1.0f;
    const float sf = hasRotF ? std::sin(rotFDeg * kDeg2Rad) : 0.0f;
    const float ca = hasRot ? std::cos(rotDeg * kDeg2Rad) : 1.0f;
    const float sa = hasRot ? std::sin(rotDeg * kDeg2Rad) : 0.0f;
    const size_t rowStride = static_cast<size_t>(srcW) * 4u;

    auto runRotBand = [&](int yStart, int yEnd) {
        for (int y = yStart; y < yEnd; ++y) {
            float vBase = (static_cast<float>(y) + 0.5f) * invH;
            float* outRow = dst + static_cast<size_t>(y) * static_cast<size_t>(outW) * 4u;
            for (int x = 0; x < outW; ++x) {
                float u = (static_cast<float>(x) + 0.5f) * invW;
                float v = vBase;
                if (hasRotF) {
                    float du = u - 0.5f, dv = v - 0.5f;
                    u = du * cf - dv * sf + 0.5f;
                    v = du * sf + dv * cf + 0.5f;
                }
                u = u * ru + ou;
                v = v * rv + ov;
                if (hasRot) {
                    float du = u - 0.5f, dv = v - 0.5f;
                    u = du * ca - dv * sa + 0.5f;
                    v = du * sa + dv * ca + 0.5f;
                }
                u = wrapClamp(u, wu);
                v = wrapClamp(v, wv);
                float fx = u * scaleX;
                float fy = v * scaleY;
                int x0 = static_cast<int>(std::floor(fx));
                int y0 = static_cast<int>(std::floor(fy));
                if (x0 < 0) x0 = 0; else if (x0 >= srcW) x0 = srcW - 1;
                if (y0 < 0) y0 = 0; else if (y0 >= srcH) y0 = srcH - 1;
                int x1 = wu ? ((x0 + 1) % srcW) : std::min(x0 + 1, srcW - 1);
                int y1 = wv ? ((y0 + 1) % srcH) : std::min(y0 + 1, srcH - 1);
                float wx = fx - static_cast<float>(x0);
                float wy = fy - static_cast<float>(y0);
                float iwx = 1.0f - wx, iwy = 1.0f - wy;
                float w00 = iwx * iwy, w10 = wx * iwy, w01 = iwx * wy, w11 = wx * wy;
                const float* row0 = src + static_cast<size_t>(y0) * rowStride;
                const float* row1 = src + static_cast<size_t>(y1) * rowStride;
                const float* c00 = row0 + static_cast<size_t>(x0) * 4u;
                const float* c10 = row0 + static_cast<size_t>(x1) * 4u;
                const float* c01 = row1 + static_cast<size_t>(x0) * 4u;
                const float* c11 = row1 + static_cast<size_t>(x1) * 4u;
                float* d = outRow + static_cast<size_t>(x) * 4u;
                d[0] = c00[0] * w00 + c10[0] * w10 + c01[0] * w01 + c11[0] * w11;
                d[1] = c00[1] * w00 + c10[1] * w10 + c01[1] * w01 + c11[1] * w11;
                d[2] = c00[2] * w00 + c10[2] * w10 + c01[2] * w01 + c11[2] * w11;
                d[3] = c00[3] * w00 + c10[3] * w10 + c01[3] * w01 + c11[3] * w11;
            }
        }
    };
    if (static_cast<size_t>(outW) * static_cast<size_t>(outH) >= 65536u && outH >= 32) {
        constexpr int kBand = 32;
        const uint32_t nBands = static_cast<uint32_t>((outH + kBand - 1) / kBand);
        gWorkerPool.parallelFor(nBands, [&](uint32_t bi) {
            const int y0 = static_cast<int>(bi) * kBand;
            runRotBand(y0, std::min(y0 + kBand, outH));
        });
    } else {
        runRotBand(0, outH);
    }
}

extern "C" __declspec(dllexport) void rp_toon_blend_layer(
    float* outRgba, int w, int h,
    const float* topRgba, int topW, int topH,
    float topR, float topG, float topB,
    const float* alphaArr, int alphaW, int alphaH, int alphaStride,
    float alphaScalar, int mode, int firstLayer) {
    if (!outRgba || w <= 0 || h <= 0) return;
    const bool resizeTop = (topRgba != nullptr && (topW != w || topH != h));
    const bool resizeAlpha = (alphaArr != nullptr && (alphaW != w || alphaH != h));
    const int aOff = (alphaStride == 4) ? 3 : 0;

    // Fast branch-hoisted path for same-resolution layers (covers 98%+ of Maya layeredTexture layers!)
    if (!resizeTop && !resizeAlpha) {
        const size_t nPx = static_cast<size_t>(w) * static_cast<size_t>(h);
        if (firstLayer) {
            if (mode == 0) {
                if (topRgba) {
                    for (size_t i = 0; i < nPx; ++i) {
                        const float* tp = topRgba + i * 4u;
                        float* d = outRgba + i * 4u;
                        d[0] = tp[0]; d[1] = tp[1]; d[2] = tp[2]; d[3] = 1.0f;
                    }
                } else {
                    for (size_t i = 0; i < nPx; ++i) {
                        float* d = outRgba + i * 4u;
                        d[0] = topR; d[1] = topG; d[2] = topB; d[3] = 1.0f;
                    }
                }
                return;
            }
            if (mode == 5 || mode == 6) {
                for (size_t i = 0; i < nPx; ++i) {
                    float* d = outRgba + i * 4u;
                    d[0] = 0.0f; d[1] = 0.0f; d[2] = 0.0f; d[3] = 1.0f;
                }
                return;
            }
            if (mode != 9) {
                if (topRgba && !alphaArr && std::fabs(alphaScalar - 1.0f) <= 1e-6f) {
                    for (size_t i = 0; i < nPx; ++i) {
                        const float* tp = topRgba + i * 4u;
                        float* d = outRgba + i * 4u;
                        d[0] = tp[0]; d[1] = tp[1]; d[2] = tp[2]; d[3] = 1.0f;
                    }
                    return;
                }
                for (size_t i = 0; i < nPx; ++i) {
                    float tr = topRgba ? topRgba[i * 4u + 0u] : topR;
                    float tg = topRgba ? topRgba[i * 4u + 1u] : topG;
                    float tb = topRgba ? topRgba[i * 4u + 2u] : topB;
                    float a = alphaArr ? alphaArr[i * static_cast<size_t>(alphaStride) + aOff] : alphaScalar;
                    float* d = outRgba + i * 4u;
                    d[0] = tr * a; d[1] = tg * a; d[2] = tb * a; d[3] = 1.0f;
                }
                return;
            }
        } else if (mode == 1) { // Over
            if (topRgba && alphaArr) {
                for (size_t i = 0; i < nPx; ++i) {
                    float a = alphaArr[i * static_cast<size_t>(alphaStride) + aOff];
                    float ia = 1.0f - a;
                    const float* tp = topRgba + i * 4u;
                    float* d = outRgba + i * 4u;
                    d[0] = tp[0] * a + d[0] * ia;
                    d[1] = tp[1] * a + d[1] * ia;
                    d[2] = tp[2] * a + d[2] * ia;
                }
                return;
            }
            if (!topRgba && alphaArr) {
                for (size_t i = 0; i < nPx; ++i) {
                    float a = alphaArr[i * static_cast<size_t>(alphaStride) + aOff];
                    float ia = 1.0f - a;
                    float* d = outRgba + i * 4u;
                    d[0] = topR * a + d[0] * ia;
                    d[1] = topG * a + d[1] * ia;
                    d[2] = topB * a + d[2] * ia;
                }
                return;
            }
            if (topRgba && !alphaArr) {
                float a = alphaScalar, ia = 1.0f - a;
                for (size_t i = 0; i < nPx; ++i) {
                    const float* tp = topRgba + i * 4u;
                    float* d = outRgba + i * 4u;
                    d[0] = tp[0] * a + d[0] * ia;
                    d[1] = tp[1] * a + d[1] * ia;
                    d[2] = tp[2] * a + d[2] * ia;
                }
                return;
            }
        } else if (mode == 6) { // Multiply
            if (topRgba && alphaArr) {
                for (size_t i = 0; i < nPx; ++i) {
                    float a = alphaArr[i * static_cast<size_t>(alphaStride) + aOff];
                    float ia = 1.0f - a;
                    const float* tp = topRgba + i * 4u;
                    float* d = outRgba + i * 4u;
                    d[0] *= (tp[0] * a + ia);
                    d[1] *= (tp[1] * a + ia);
                    d[2] *= (tp[2] * a + ia);
                }
                return;
            }
            if (!topRgba && alphaArr) {
                for (size_t i = 0; i < nPx; ++i) {
                    float a = alphaArr[i * static_cast<size_t>(alphaStride) + aOff];
                    float ia = 1.0f - a;
                    float* d = outRgba + i * 4u;
                    d[0] *= (topR * a + ia);
                    d[1] *= (topG * a + ia);
                    d[2] *= (topB * a + ia);
                }
                return;
            }
            if (topRgba && !alphaArr) {
                float a = alphaScalar, ia = 1.0f - a;
                for (size_t i = 0; i < nPx; ++i) {
                    const float* tp = topRgba + i * 4u;
                    float* d = outRgba + i * 4u;
                    d[0] *= (tp[0] * a + ia);
                    d[1] *= (tp[1] * a + ia);
                    d[2] *= (tp[2] * a + ia);
                }
                return;
            }
        } else if (mode == 4) { // Add
            for (size_t i = 0; i < nPx; ++i) {
                float tr = topRgba ? topRgba[i * 4u + 0u] : topR;
                float tg = topRgba ? topRgba[i * 4u + 1u] : topG;
                float tb = topRgba ? topRgba[i * 4u + 2u] : topB;
                float a = alphaArr ? alphaArr[i * static_cast<size_t>(alphaStride) + aOff] : alphaScalar;
                float* d = outRgba + i * 4u;
                d[0] += tr * a; d[1] += tg * a; d[2] += tb * a;
            }
            return;
        }
    }

    // Bilinear resampling tables for mismatched layer resolutions (eliminates blocky nearest-neighbor artifacts!)
    std::vector<int> tx0, tx1, ty0, ty1, ax0, ax1, ay0, ay1;
    std::vector<float> tfx, tfy, afx, afy;
    if (resizeTop) {
        tx0.resize(static_cast<size_t>(w)); tx1.resize(static_cast<size_t>(w)); tfx.resize(static_cast<size_t>(w));
        ty0.resize(static_cast<size_t>(h)); ty1.resize(static_cast<size_t>(h)); tfy.resize(static_cast<size_t>(h));
        for (int x = 0; x < w; ++x) {
            double u = (w > 1) ? ((static_cast<double>(x) + 0.5) * topW / w - 0.5) : 0.0;
            u = std::clamp(u, 0.0, static_cast<double>(std::max(topW - 1, 0)));
            int i0 = static_cast<int>(std::floor(u));
            tx0[x] = i0; tx1[x] = std::min(i0 + 1, std::max(topW - 1, 0)); tfx[x] = static_cast<float>(u - i0);
        }
        for (int y = 0; y < h; ++y) {
            double v = (h > 1) ? ((static_cast<double>(y) + 0.5) * topH / h - 0.5) : 0.0;
            v = std::clamp(v, 0.0, static_cast<double>(std::max(topH - 1, 0)));
            int j0 = static_cast<int>(std::floor(v));
            ty0[y] = j0; ty1[y] = std::min(j0 + 1, std::max(topH - 1, 0)); tfy[y] = static_cast<float>(v - j0);
        }
    }
    if (resizeAlpha) {
        ax0.resize(static_cast<size_t>(w)); ax1.resize(static_cast<size_t>(w)); afx.resize(static_cast<size_t>(w));
        ay0.resize(static_cast<size_t>(h)); ay1.resize(static_cast<size_t>(h)); afy.resize(static_cast<size_t>(h));
        for (int x = 0; x < w; ++x) {
            double u = (w > 1) ? ((static_cast<double>(x) + 0.5) * alphaW / w - 0.5) : 0.0;
            u = std::clamp(u, 0.0, static_cast<double>(std::max(alphaW - 1, 0)));
            int i0 = static_cast<int>(std::floor(u));
            ax0[x] = i0; ax1[x] = std::min(i0 + 1, std::max(alphaW - 1, 0)); afx[x] = static_cast<float>(u - i0);
        }
        for (int y = 0; y < h; ++y) {
            double v = (h > 1) ? ((static_cast<double>(y) + 0.5) * alphaH / h - 0.5) : 0.0;
            v = std::clamp(v, 0.0, static_cast<double>(std::max(alphaH - 1, 0)));
            int j0 = static_cast<int>(std::floor(v));
            ay0[y] = j0; ay1[y] = std::min(j0 + 1, std::max(alphaH - 1, 0)); afy[y] = static_cast<float>(v - j0);
        }
    }
    for (int y = 0; y < h; ++y) {
        float* oRow = outRgba + static_cast<size_t>(y) * static_cast<size_t>(w) * 4u;
        const float* tRow0 = topRgba ? (topRgba + static_cast<size_t>(resizeTop ? ty0[y] : y) * static_cast<size_t>(topW) * 4u) : nullptr;
        const float* tRow1 = topRgba ? (topRgba + static_cast<size_t>(resizeTop ? ty1[y] : y) * static_cast<size_t>(topW) * 4u) : nullptr;
        const float wtY = resizeTop ? tfy[y] : 0.0f;
        const float* aRow0 = alphaArr ? (alphaArr + static_cast<size_t>(resizeAlpha ? ay0[y] : y) * static_cast<size_t>(alphaW) * static_cast<size_t>(alphaStride)) : nullptr;
        const float* aRow1 = alphaArr ? (alphaArr + static_cast<size_t>(resizeAlpha ? ay1[y] : y) * static_cast<size_t>(alphaW) * static_cast<size_t>(alphaStride)) : nullptr;
        const float waY = resizeAlpha ? afy[y] : 0.0f;
        for (int x = 0; x < w; ++x) {
            float tr = topR, tg = topG, tb = topB;
            if (tRow0) {
                if (resizeTop) {
                    const float* p00 = tRow0 + static_cast<size_t>(tx0[x]) * 4u;
                    const float* p10 = tRow0 + static_cast<size_t>(tx1[x]) * 4u;
                    const float* p01 = tRow1 + static_cast<size_t>(tx0[x]) * 4u;
                    const float* p11 = tRow1 + static_cast<size_t>(tx1[x]) * 4u;
                    float wx = tfx[x];
                    float r0 = p00[0] + (p10[0] - p00[0]) * wx, r1 = p01[0] + (p11[0] - p01[0]) * wx;
                    float g0 = p00[1] + (p10[1] - p00[1]) * wx, g1 = p01[1] + (p11[1] - p01[1]) * wx;
                    float b0 = p00[2] + (p10[2] - p00[2]) * wx, b1 = p01[2] + (p11[2] - p01[2]) * wx;
                    tr = r0 + (r1 - r0) * wtY;
                    tg = g0 + (g1 - g0) * wtY;
                    tb = b0 + (b1 - b0) * wtY;
                } else {
                    const float* tp = tRow0 + static_cast<size_t>(x) * 4u;
                    tr = tp[0]; tg = tp[1]; tb = tp[2];
                }
            }
            float a = alphaScalar;
            if (aRow0) {
                if (resizeAlpha) {
                    float a00 = aRow0[static_cast<size_t>(ax0[x]) * static_cast<size_t>(alphaStride) + aOff];
                    float a10 = aRow0[static_cast<size_t>(ax1[x]) * static_cast<size_t>(alphaStride) + aOff];
                    float a01 = aRow1[static_cast<size_t>(ax0[x]) * static_cast<size_t>(alphaStride) + aOff];
                    float a11 = aRow1[static_cast<size_t>(ax1[x]) * static_cast<size_t>(alphaStride) + aOff];
                    float wx = afx[x];
                    float ar0 = a00 + (a10 - a00) * wx;
                    float ar1 = a01 + (a11 - a01) * wx;
                    a = ar0 + (ar1 - ar0) * waY;
                } else {
                    a = aRow0[static_cast<size_t>(x) * static_cast<size_t>(alphaStride) + aOff];
                }
            }
            float* d = oRow + static_cast<size_t>(x) * 4u;
            if (mode == 0) {
                d[0] = tr; d[1] = tg; d[2] = tb;
                if (firstLayer) d[3] = 1.0f;
                continue;
            }
            if (firstLayer) {
                d[3] = 1.0f;
                if (mode == 5 || mode == 6) {
                    d[0] = 0.0f; d[1] = 0.0f; d[2] = 0.0f;
                } else if (mode == 9) {
                    d[0] = std::min(0.0f, tr) * a;
                    d[1] = std::min(0.0f, tg) * a;
                    d[2] = std::min(0.0f, tb) * a;
                } else {
                    d[0] = tr * a; d[1] = tg * a; d[2] = tb * a;
                }
                continue;
            }
            float br = d[0], bg = d[1], bb = d[2];
            float ia = 1.0f - a;
            switch (mode) {
                case 4: // Add
                    d[0] = br + tr * a;
                    d[1] = bg + tg * a;
                    d[2] = bb + tb * a;
                    break;
                case 5: // Subtract
                    d[0] = std::max(br - tr * a, 0.0f);
                    d[1] = std::max(bg - tg * a, 0.0f);
                    d[2] = std::max(bb - tb * a, 0.0f);
                    break;
                case 6: // Multiply
                    d[0] = br * (tr * a + ia);
                    d[1] = bg * (tg * a + ia);
                    d[2] = bb * (tb * a + ia);
                    break;
                case 7: // Difference
                    d[0] = std::fabs(br - tr) * a + br * ia;
                    d[1] = std::fabs(bg - tg) * a + bg * ia;
                    d[2] = std::fabs(bb - tb) * a + bb * ia;
                    break;
                case 8: // Lighten
                    d[0] = std::max(br, tr) * a + br * ia;
                    d[1] = std::max(bg, tg) * a + bg * ia;
                    d[2] = std::max(bb, tb) * a + bb * ia;
                    break;
                case 9: // Darken
                    d[0] = std::min(br, tr) * a + br * ia;
                    d[1] = std::min(bg, tg) * a + bg * ia;
                    d[2] = std::min(bb, tb) * a + bb * ia;
                    break;
                case 10: // Arnold layer_rgba hard_light (Maya layeredTexture Saturate -> mtoa hard_light; branches on b <= 0.5)
                    {
                        auto hl = [](float b, float t) -> float {
                            return (b <= 0.5f) ? (2.0f * b * t) : (1.0f - 2.0f * (1.0f - b) * (1.0f - t));
                        };
                        d[0] = br + (hl(br, tr) - br) * a;
                        d[1] = bg + (hl(bg, tg) - bg) * a;
                        d[2] = bb + (hl(bb, tb) - bb) * a;
                    }
                    break;
                case 11: // Arnold layer_rgba exclusion (Maya layeredTexture Desaturate -> mtoa exclusion)
                    d[0] = br + ((br + tr - 2.0f * br * tr) - br) * a;
                    d[1] = bg + ((bg + tg - 2.0f * bg * tg) - bg) * a;
                    d[2] = bb + ((bb + tb - 2.0f * bb * tb) - bb) * a;
                    break;
                case 12: // Illuminate
                    d[0] = br * (2.0f * tr * a + ia);
                    d[1] = bg * (2.0f * tg * a + ia);
                    d[2] = bb * (2.0f * tb * a + ia);
                    break;
                default: // Over (mode 1 and fallback)
                    d[0] = tr * a + br * ia;
                    d[1] = tg * a + bg * ia;
                    d[2] = tb * a + bb * ia;
                    break;
            }
        }
    }
}

static void remapHsvKernel(
    const float* src, float* dst, int numPixels, int stride,
    float imin, float imax, float omin, float omax,
    const float* hLut512, const float* sLut512, const float* vLut512) {
    if (!src || !dst || numPixels <= 0) return;
    const float invSpan = 1.0f / std::max(imax - imin, 1e-6f);
    const float outSpan = omax - omin;
    auto lutLookup = [](const float* lut, float t) -> float {
        int idx = static_cast<int>(t * 511.0f);
        if (idx < 0) idx = 0; else if (idx > 511) idx = 511;
        return lut[idx];
    };
    const bool valOnly = (!hLut512 && !sLut512);
    auto runRange = [&](int iStart, int iEnd) {
        if (valOnly) {
            for (int i = iStart; i < iEnd; ++i) {
                const float* s = src + static_cast<size_t>(i) * static_cast<size_t>(stride);
                float* d = dst + static_cast<size_t>(i) * static_cast<size_t>(stride);
                float r = s[0], g = s[1], b = s[2];
                float v = std::max(r, std::max(g, b));
                float vn = (v - imin) * invSpan;
                if (vn < 0.0f) vn = 0.0f; else if (vn > 1.0f) vn = 1.0f;
                float vm = vLut512 ? lutLookup(vLut512, vn) : vn;
                float vNew = omin + vm * outSpan;
                if (v > 1e-7f) {
                    float sc = vNew / v;
                    d[0] = r * sc;
                    d[1] = g * sc;
                    d[2] = b * sc;
                } else {
                    d[0] = vNew;
                    d[1] = vNew;
                    d[2] = vNew;
                }
                if (stride == 4) d[3] = s[3];
            }
            return;
        }
        for (int i = iStart; i < iEnd; ++i) {
            const float* sp = src + static_cast<size_t>(i) * static_cast<size_t>(stride);
            float* dp = dst + static_cast<size_t>(i) * static_cast<size_t>(stride);
            float r = sp[0], g = sp[1], b = sp[2];
            float mx = std::max(r, std::max(g, b));
            float mn = std::min(r, std::min(g, b));
            float df = mx - mn;
            float h = 0.0f;
            if (df > 1e-7f) {
                if (mx == r) h = std::fmod((g - b) / df, 6.0f) / 6.0f;
                else if (mx == g) h = ((b - r) / df + 2.0f) / 6.0f;
                else h = ((r - g) / df + 4.0f) / 6.0f;
                if (h < 0.0f) h += 1.0f;
            }
            float sat = (mx > 1e-7f) ? (df / mx) : 0.0f;
            float v = mx;
            float vn = (v - imin) * invSpan;
            if (vn < 0.0f) vn = 0.0f; else if (vn > 1.0f) vn = 1.0f;
            if (hLut512) h = lutLookup(hLut512, h);
            if (sLut512) sat = lutLookup(sLut512, sat);
            float vm = vLut512 ? lutLookup(vLut512, vn) : vn;
            v = omin + vm * outSpan;
            float h6 = (h - std::floor(h)) * 6.0f;
            int hi = static_cast<int>(h6) % 6;
            float f = h6 - std::floor(h6);
            float p = v * (1.0f - sat);
            float q = v * (1.0f - f * sat);
            float t = v * (1.0f - (1.0f - f) * sat);
            switch (hi) {
                case 0: dp[0] = v; dp[1] = t; dp[2] = p; break;
                case 1: dp[0] = q; dp[1] = v; dp[2] = p; break;
                case 2: dp[0] = p; dp[1] = v; dp[2] = t; break;
                case 3: dp[0] = p; dp[1] = q; dp[2] = v; break;
                case 4: dp[0] = t; dp[1] = p; dp[2] = v; break;
                default: dp[0] = v; dp[1] = p; dp[2] = q; break;
            }
            if (stride == 4) dp[3] = sp[3];
        }
    };
    if (numPixels >= 32768) {
        constexpr int kChunk = 16384;
        const uint32_t nChunks = static_cast<uint32_t>((numPixels + kChunk - 1) / kChunk);
        gWorkerPool.parallelFor(nChunks, [&](uint32_t ci) {
            const int i0 = static_cast<int>(ci) * kChunk;
            runRange(i0, std::min(i0 + kChunk, numPixels));
        });
    } else {
        runRange(0, numPixels);
    }
}

extern "C" __declspec(dllexport) void rp_toon_remap_hsv_rgba(
    const float* srcRgba, float* dstRgba, int numPixels,
    float imin, float imax, float omin, float omax,
    const float* hLut512, const float* sLut512, const float* vLut512) {
    remapHsvKernel(srcRgba, dstRgba, numPixels, 4, imin, imax, omin, omax, hLut512, sLut512, vLut512);
}

extern "C" __declspec(dllexport) void rp_toon_remap_hsv_rgb(
    const float* srcRgb, float* dstRgb, int numPixels,
    float imin, float imax, float omin, float omax,
    const float* hLut512, const float* sLut512, const float* vLut512) {
    remapHsvKernel(srcRgb, dstRgb, numPixels, 3, imin, imax, omin, omax, hLut512, sLut512, vLut512);
}

extern "C" __declspec(dllexport) void rp_toon_remap_value_rgba(
    const float* srcRgba, float* dstRgba, int numPixels,
    int chMode, int alphaIsLum, float ag, float ao,
    float imin, float imax, float omin, float omax,
    const float* vLut512) {
    // chMode: 0=R, 1=G, 2=B, 3=Alpha(file), 4=Alpha(non-file luma)
    if (!srcRgba || !dstRgba || numPixels <= 0) return;
    const float invSpan = 1.0f / std::max(imax - imin, 1e-6f);
    const float outSpan = omax - omin;
    const bool hasGain = std::fabs(ag - 1.0f) > 1e-5f;
    const bool hasOff = std::fabs(ao) > 1e-5f;
    auto runRange = [&](int iStart, int iEnd) {
        for (int i = iStart; i < iEnd; ++i) {
            const float* s = srcRgba + static_cast<size_t>(i) * 4u;
            float ch = 0.0f;
            if (chMode == 3) {
                ch = alphaIsLum ? (0.2126f * s[0] + 0.7152f * s[1] + 0.0722f * s[2]) : s[3];
                if (hasGain) ch *= ag;
                if (hasOff) ch += ao;
                if (ch < 0.0f) ch = 0.0f; else if (ch > 1.0f) ch = 1.0f;
            } else if (chMode == 4) {
                ch = 0.2126f * s[0] + 0.7152f * s[1] + 0.0722f * s[2];
                if (ch < 0.0f) ch = 0.0f; else if (ch > 1.0f) ch = 1.0f;
            } else if (chMode == 1) {
                ch = s[1];
            } else if (chMode == 2) {
                ch = s[2];
            } else {
                ch = s[0];
            }
            float t = (ch - imin) * invSpan;
            if (t < 0.0f) t = 0.0f; else if (t > 1.0f) t = 1.0f;
            float cv = t;
            if (vLut512) {
                int idx = static_cast<int>(t * 511.0f);
                if (idx < 0) idx = 0; else if (idx > 511) idx = 511;
                cv = vLut512[idx];
            }
            float ov = omin + cv * outSpan;
            float oa = ov < 0.0f ? 0.0f : (ov > 1.0f ? 1.0f : ov);
            float* d = dstRgba + static_cast<size_t>(i) * 4u;
            d[0] = ov;
            d[1] = ov;
            d[2] = ov;
            d[3] = oa;
        }
    };
    if (numPixels >= 32768) {
        constexpr int kChunk = 16384;
        const uint32_t nChunks = static_cast<uint32_t>((numPixels + kChunk - 1) / kChunk);
        gWorkerPool.parallelFor(nChunks, [&](uint32_t ci) {
            const int i0 = static_cast<int>(ci) * kChunk;
            runRange(i0, std::min(i0 + kChunk, numPixels));
        });
    } else {
        runRange(0, numPixels);
    }
}

extern "C" __declspec(dllexport) void rp_toon_decode_u8_rgba(
    const uint8_t* srcTopDown, int w, int h, int rowStrideBytes,
    float* dstBottomUpF32, int isSrgb, int toAcescg) {
    if (!srcTopDown || !dstBottomUpF32 || w <= 0 || h <= 0) return;
    static float srgbLut[256];
    static float linLut[256];
    static bool lutInit = []() {
        for (int i = 0; i < 256; ++i) {
            float x = static_cast<float>(i) / 255.0f;
            linLut[i] = x;
            srgbLut[i] = (x <= 0.04045f) ? (x / 12.92f) : std::pow((x + 0.055f) / 1.055f, 2.4f);
        }
        return true;
    }();
    (void)lutInit;
    const float* lut = isSrgb ? srgbLut : linLut;
    auto runRows = [&](int yStart, int yEnd) {
        for (int y = yStart; y < yEnd; ++y) {
            const uint8_t* sRow = srcTopDown + static_cast<size_t>(h - 1 - y) * static_cast<size_t>(rowStrideBytes);
            float* dRow = dstBottomUpF32 + static_cast<size_t>(y) * static_cast<size_t>(w) * 4u;
            if (isSrgb && toAcescg) {
                for (int x = 0; x < w; ++x) {
                    float r = lut[sRow[x * 4 + 0]];
                    float g = lut[sRow[x * 4 + 1]];
                    float b = lut[sRow[x * 4 + 2]];
                    float a = linLut[sRow[x * 4 + 3]];
                    dRow[x * 4 + 0] = 0.6130974024f * r + 0.3395231462f * g + 0.0473794514f * b;
                    dRow[x * 4 + 1] = 0.0701937225f * r + 0.9163538791f * g + 0.0134523985f * b;
                    dRow[x * 4 + 2] = 0.0206155929f * r + 0.1095697729f * g + 0.8698146342f * b;
                    dRow[x * 4 + 3] = a;
                }
            } else {
                for (int x = 0; x < w; ++x) {
                    dRow[x * 4 + 0] = lut[sRow[x * 4 + 0]];
                    dRow[x * 4 + 1] = lut[sRow[x * 4 + 1]];
                    dRow[x * 4 + 2] = lut[sRow[x * 4 + 2]];
                    dRow[x * 4 + 3] = linLut[sRow[x * 4 + 3]];
                }
            }
        }
    };
    if (static_cast<size_t>(w) * static_cast<size_t>(h) >= 65536u && h >= 32) {
        constexpr int kBand = 32;
        const uint32_t nBands = static_cast<uint32_t>((h + kBand - 1) / kBand);
        gWorkerPool.parallelFor(nBands, [&](uint32_t bi) {
            const int y0 = static_cast<int>(bi) * kBand;
            runRows(y0, std::min(y0 + kBand, h));
        });
    } else {
        runRows(0, h);
    }
}

// Native C++ Maya scene mesh + shadingEngine + face-range + dual-UV scanner (~20-40x faster than Python MItDag/NumPy!)
// Format per line:
//   Single-SG mesh:  S\t<fullPath>\t<nPoly>\t<uv1Idx>\t<sgName>
//   No-SG mesh:      N\t<fullPath>\t<nPoly>\t<uv1Idx>
//   Multi-SG mesh:   M\t<fullPath>\t<nPoly>\t<uv1Idx>\t<hasUnassigned>\t<sg0>|<r0,r1,...>\t<sg1>|...
//   where ranges are compact "a" or "a:b" or "*" (all faces of mesh).
static std::string gSceneMeshScanBuf;
extern "C" __declspec(dllexport) const char* rp_toon_scan_scene_meshes() {
    gSceneMeshScanBuf.clear();
    gSceneMeshScanBuf.reserve(65536u);
    MStatus st;
    MItDag it(MItDag::kDepthFirst, MFn::kMesh, &st);
    if (!st) return "";

    std::string tmpNum;
    auto appendInt = [&](int v) {
        char nb[24];
        int len = std::snprintf(nb, sizeof(nb), "%d", v);
        if (len > 0) gSceneMeshScanBuf.append(nb, static_cast<size_t>(len));
    };

    for (; !it.isDone(); it.next()) {
        MDagPath path;
        if (!it.getPath(path) || !path.isValid()) continue;
        MFnDagNode fnDag(path, &st);
        if (!st || fnDag.isIntermediateObject()) continue;
        MFnMesh fn(path, &st);
        if (!st) continue;
        const int nPoly = fn.numPolygons(&st);
        if (!st || nPoly <= 0) continue;

        MObjectArray engines;
        MIntArray faceSgIds;
        bool allSingleFull = false;
        if (!getMeshConnectedShadersFast(path, nPoly, engines, faceSgIds, true, &allSingleFull)) continue;

        // Detect 2nd non-empty UV set natively in C++ (avoids 1,356+ Python getUVSetNames/numUVs calls!)
        int uv1Idx = -1;
        MStringArray uvNames;
        if (fn.getUVSetNames(uvNames) && uvNames.length() > 1u) {
            int nonEmptyCount = 0;
            for (unsigned ui = 0; ui < uvNames.length(); ++ui) {
                MStatus uSt;
                if (fn.numUVs(uvNames[ui], &uSt) > 0 && uSt) {
                    ++nonEmptyCount;
                    if (nonEmptyCount == 2) {
                        uv1Idx = static_cast<int>(ui);
                        break;
                    }
                }
            }
        }

        const MString fpM = path.fullPathName(&st);
        const char* fp = fpM.asChar();
        const unsigned nEng = engines.length();
        if (nEng == 0u) {
            gSceneMeshScanBuf.append("N\t");
            gSceneMeshScanBuf.append(fp);
            gSceneMeshScanBuf.push_back('\t');
            appendInt(nPoly);
            gSceneMeshScanBuf.push_back('\t');
            appendInt(uv1Idx);
            gSceneMeshScanBuf.push_back('\n');
            continue;
        }
        if (nEng == 1u) {
            MFnDependencyNode fnSg(engines[0], &st);
            const char* sgName = st ? fnSg.name().asChar() : "";
            bool hasUnassigned = false;
            if (!allSingleFull) {
                const unsigned nF = faceSgIds.length();
                if (nF < static_cast<unsigned>(nPoly)) {
                    hasUnassigned = true;
                } else {
                    for (unsigned fi = 0; fi < nF; ++fi) {
                        if (faceSgIds[fi] != 0) { hasUnassigned = true; break; }
                    }
                }
            }
            if (!hasUnassigned) {
                gSceneMeshScanBuf.append("S\t");
                gSceneMeshScanBuf.append(fp);
                gSceneMeshScanBuf.push_back('\t');
                appendInt(nPoly);
                gSceneMeshScanBuf.push_back('\t');
                appendInt(uv1Idx);
                gSceneMeshScanBuf.push_back('\t');
                gSceneMeshScanBuf.append(sgName);
                gSceneMeshScanBuf.push_back('\n');
                continue;
            }
        }

        // Multi-SG or partially assigned mesh: build compact face runs per slot in O(nPoly) C++!
        std::vector<std::vector<std::pair<int, int>>> slotRuns(nEng);
        std::vector<int> slotFaceCounts(nEng, 0);
        bool hasUnassigned = false;
        const int nF = static_cast<int>(std::min<unsigned>(faceSgIds.length(), static_cast<unsigned>(nPoly)));
        int curSlot = -2;
        int runStart = 0;
        for (int fi = 0; fi < nF; ++fi) {
            int s = faceSgIds[fi];
            if (s < 0 || s >= static_cast<int>(nEng)) {
                hasUnassigned = true;
                s = -1;
            }
            if (s != curSlot) {
                if (curSlot >= 0) {
                    slotRuns[static_cast<size_t>(curSlot)].emplace_back(runStart, fi - 1);
                }
                curSlot = s;
                runStart = fi;
            }
            if (s >= 0) ++slotFaceCounts[static_cast<size_t>(s)];
        }
        if (curSlot >= 0) {
            slotRuns[static_cast<size_t>(curSlot)].emplace_back(runStart, nF - 1);
        }
        if (nF < nPoly) hasUnassigned = true;

        gSceneMeshScanBuf.append("M\t");
        gSceneMeshScanBuf.append(fp);
        gSceneMeshScanBuf.push_back('\t');
        appendInt(nPoly);
        gSceneMeshScanBuf.push_back('\t');
        appendInt(uv1Idx);
        gSceneMeshScanBuf.push_back('\t');
        gSceneMeshScanBuf.push_back(hasUnassigned ? '1' : '0');
        for (unsigned si = 0; si < nEng; ++si) {
            if (slotFaceCounts[si] <= 0) continue;
            MFnDependencyNode fnSg(engines[si], &st);
            const char* sgName = st ? fnSg.name().asChar() : "";
            gSceneMeshScanBuf.push_back('\t');
            gSceneMeshScanBuf.append(sgName);
            gSceneMeshScanBuf.push_back('|');
            if (slotFaceCounts[si] == nPoly) {
                gSceneMeshScanBuf.push_back('*');
            } else {
                const auto& runs = slotRuns[si];
                for (size_t ri = 0; ri < runs.size(); ++ri) {
                    if (ri > 0) gSceneMeshScanBuf.push_back(',');
                    appendInt(runs[ri].first);
                    if (runs[ri].second != runs[ri].first) {
                        gSceneMeshScanBuf.push_back(':');
                        appendInt(runs[ri].second);
                    }
                }
            }
        }
        gSceneMeshScanBuf.push_back('\n');
    }
    return gSceneMeshScanBuf.c_str();
}

extern "C" __declspec(dllexport) void rp_toon_flush_panel_events() {
    flushCppPanelEvents();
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
    if (!gToolChangedCbId) {
        MStatus cbSt;
        gToolChangedCbId = MEventMessage::addEventCallback("PostToolChanged", onToolChangedCallback, nullptr, &cbSt);
        if (!cbSt) gToolChangedCbId = 0;
    }
    installPanelWatchCallbacks();
    gQuadDrawCheckedOnce = false;
    return MS::kSuccess;
}

MStatus uninitializePlugin(MObject) {
    clearPanelWatchCallbacks();
    if (gToolChangedCbId) {
        MMessage::removeCallback(gToolChangedCbId);
        gToolChangedCbId = 0;
    }
    gQuadDrawActive = false;
    gModelingToolActive = false;
    gQuadDrawCheckedOnce = false;
    gQuadDrawOverrideMode = -1;
    gDefaultMatOverrideMode = -1;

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
    gActiveAiToonAllObjects.clear();
    gActiveAiToonOpaqueObjects.clear();
    gActiveAiToonTransparentObjects.clear();
    gShadowCasterObjects.clear();
    gQuadDrawBgObjects.clear();
    gQuadDrawActiveObjects.clear();
    gOverlayNonMeshCache.clear();
    gOverlayImagePlaneCache.clear();
    gOverlayFrameSet.clear();
    gUseOverlayObjectSet = false;
    gHasOverlayImagePlanes = false;
    gOverlayCacheRev = ~0u;
    gOverlayCacheGeomGen = ~0u;
    gOverlayCacheFrame = ~0u;
    gHasQuadDrawBg = false;
    gHasQuadDrawActive = false;
    gHasOpaqueToon = false;
    gHasTransparentToon = false;
    gPendingToonObjects.clear();
    gNonToonObjects.clear();
    gHasNonToonObjects = false;
    releaseShadowResources();
    releaseTextures();
    releaseRtxGlResources();
    waitRtxPreinit();
    gRtxAsync.shutdown();
    gWorkerPool.shutdown();
    gRtxEngine.shutdown();

    if (gOpaqueBlend) { MStateManager::releaseBlendState(gOpaqueBlend); gOpaqueBlend = nullptr; }
    if (gAlphaBlend) { MStateManager::releaseBlendState(gAlphaBlend); gAlphaBlend = nullptr; }
    if (gShadowRaster) { MStateManager::releaseRasterizerState(gShadowRaster); gShadowRaster = nullptr; }
    if (gToonDepth) { MStateManager::releaseDepthStencilState(gToonDepth); gToonDepth = nullptr; }
    if (gTransparentDepth) { MStateManager::releaseDepthStencilState(gTransparentDepth); gTransparentDepth = nullptr; }
    if (gShadowDepth) { MStateManager::releaseDepthStencilState(gShadowDepth); gShadowDepth = nullptr; }
    if (gAnisoSampler) { MStateManager::releaseSamplerState(gAnisoSampler); gAnisoSampler = nullptr; }

    return MS::kSuccess;
}
