#include "fsr_backend.h"

#include "fsr_sdk/api/include/dx12/ffx_api_dx12.h"
#include "fsr_sdk/framegeneration/include/ffx_framegeneration.h"
#include "fsr_sdk/upscalers/include/ffx_upscale.h"
#include <algorithm>
#include <cmath>
#include <cstring>
#include <filesystem>

namespace reatoon_rtx {
namespace {

struct Sizes {
    uint32_t rw = 0, rh = 0, dw = 0, dh = 0;
    bool operator==(const Sizes& o) const {
        return rw == o.rw && rh == o.rh && dw == o.dw && dh == o.dh;
    }
    bool valid() const {
        return rw && rh && rw <= dw && rh <= dh && dw <= D3D12_REQ_TEXTURE2D_U_OR_V_DIMENSION
               && dh <= D3D12_REQ_TEXTURE2D_U_OR_V_DIMENSION;
    }
};

bool texture(ID3D12Resource* resource, uint32_t width, uint32_t height, bool writable = false) {
    if (!resource) return false;
    const auto desc = resource->GetDesc();
    return desc.Dimension == D3D12_RESOURCE_DIMENSION_TEXTURE2D && desc.Width == width && desc.Height == height
        && desc.SampleDesc.Count == 1 && (!writable || (desc.Flags & D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS));
}

template<class Desc>
void setCamera(Desc& d, const FsrFrame& f) {
    d.jitterOffset = {f.jitterX, f.jitterY};
    d.motionVectorScale = {f.motionScaleX, f.motionScaleY};
    d.frameTimeDelta = (std::max)(.01f, f.deltaMs);
    d.cameraNear = f.nearPlane;
    d.cameraFar = f.farPlane;
    d.cameraFovAngleVertical = f.verticalFov;
    d.viewSpaceToMetersFactor = f.metersPerUnit;
}

bool validCamera(const FsrFrame& f) {
    return f.nearPlane > 0 && f.farPlane > f.nearPlane && f.verticalFov > 0 && f.verticalFov < 3.141593f
        && std::isfinite(f.deltaMs) && std::isfinite(f.jitterX) && std::isfinite(f.jitterY);
}

struct Effect {
    HMODULE dll = nullptr;
    PfnFfxCreateContext create = nullptr;
    PfnFfxDestroyContext destroy = nullptr;
    PfnFfxConfigure configure = nullptr;
    PfnFfxQuery query = nullptr;
    PfnFfxDispatch dispatch = nullptr;
    ffxContext context = nullptr;
    Sizes sizes{};
    bool available = false;
    bool needsReset = true;
    std::string label;

    void identify(const char* effectName) {
        label = effectName;
        ffxQueryGetProviderVersion version{};
        version.header.type = FFX_API_QUERY_DESC_TYPE_GET_PROVIDER_VERSION;
        if (query(&context, &version.header) == FFX_API_RETURN_OK && version.versionName) {
            label += " (";
            label += version.versionName;
            label += ")";
        }
    }

    void clearContext() {
        if (context) destroy(&context, nullptr);
        context = nullptr;
        sizes = {};
        needsReset = true;
    }
    void close() {
        clearContext();
        if (dll) FreeLibrary(dll);
        *this = {};
    }

    // Each signed AMD effect DLL exposes the full public ABI, including its fallback
    // provider. Resolve each separately so FG can be used independently of upscaling.
    void load(const std::filesystem::path& path, ID3D12Device* device, uint64_t effectType) {
        dll = LoadLibraryExW(path.c_str(), nullptr, LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_DEFAULT_DIRS);
        if (!dll) return;
        create = reinterpret_cast<PfnFfxCreateContext>(GetProcAddress(dll, "ffxCreateContext"));
        destroy = reinterpret_cast<PfnFfxDestroyContext>(GetProcAddress(dll, "ffxDestroyContext"));
        configure = reinterpret_cast<PfnFfxConfigure>(GetProcAddress(dll, "ffxConfigure"));
        query = reinterpret_cast<PfnFfxQuery>(GetProcAddress(dll, "ffxQuery"));
        dispatch = reinterpret_cast<PfnFfxDispatch>(GetProcAddress(dll, "ffxDispatch"));
        if (!create || !destroy || !configure || !query || !dispatch) return;
        uint64_t count = 0;
        ffxQueryDescGetVersions versions{};
        versions.header.type = FFX_API_QUERY_DESC_TYPE_GET_VERSIONS;
        versions.createDescType = effectType;
        versions.device = device;
        versions.outputCount = &count;
        available = query(nullptr, &versions.header) == FFX_API_RETURN_OK && count > 0;
    }
};

} // namespace

struct FsrBackend::Impl {
    ID3D12Device* device = nullptr; // The engine owns the device through shutdown.
    Effect sr, fg;
    DXGI_FORMAT format = DXGI_FORMAT_UNKNOWN;
    bool inverted = true;
    uint64_t frameID = 0;
    std::string message = "FSR not initialized";

    bool failed(const char* operation, uint32_t code) {
        message = std::string(operation) + " (AMD error " + std::to_string(code) + ")";
        return false;
    }
    bool invalid(const char* description) {
        message = description;
        return false;
    }
};

FsrBackend::FsrBackend() : impl_(new Impl) {}
FsrBackend::~FsrBackend() { shutdown(); }

bool FsrBackend::initialize(ID3D12Device* device, const std::wstring& pluginDirectory) {
    if (!device || !std::filesystem::path(pluginDirectory).is_absolute())
        return impl_->invalid("FSR requires a device and an absolute plugin directory");
    if (impl_->device == device) return upscaleAvailable() || frameGenerationAvailable();
    shutdown();
    auto& p = *impl_;
    p.device = device;
    const auto dir = std::filesystem::path(pluginDirectory);
    p.sr.load(dir / L"amd_fidelityfx_upscaler_dx12.dll", device, FFX_API_CREATE_CONTEXT_DESC_TYPE_UPSCALE);
    p.fg.load(dir / L"amd_fidelityfx_framegeneration_dx12.dll", device, FFX_API_CREATE_CONTEXT_DESC_TYPE_FRAMEGENERATION);
    p.message = p.sr.available && p.fg.available ? "AMD FSR upscale and frame generation available" :
                p.sr.available ? "AMD FSR upscale available" :
                p.fg.available ? "AMD FSR frame generation available" : "No compatible AMD FSR provider";
    return p.sr.available || p.fg.available;
}

bool FsrBackend::upscaleAvailable() const { return impl_->sr.available; }
bool FsrBackend::frameGenerationAvailable() const { return impl_->fg.available; }
const std::string& FsrBackend::status() const { return impl_->message; }

bool FsrBackend::ensureUpscale(uint32_t rw, uint32_t rh, uint32_t dw, uint32_t dh) {
    auto& p = *impl_;
    auto& e = p.sr;
    const Sizes sizes{rw,rh,dw,dh};
    if (!e.available || !sizes.valid()) return p.invalid("Invalid or unavailable FSR upscaling configuration");
    if (e.context && sizes == e.sizes) return true;
    e.clearContext();
    ffxCreateContextDescUpscaleVersion version{};
    version.header.type = FFX_API_CREATE_CONTEXT_DESC_TYPE_UPSCALE_VERSION;
    version.version = FFX_UPSCALER_VERSION;
    ffxCreateBackendDX12Desc backend{};
    backend.header = {FFX_API_CREATE_CONTEXT_DESC_TYPE_BACKEND_DX12, &version.header};
    backend.device = p.device;
    ffxCreateContextDescUpscale d{};
    d.header = {FFX_API_CREATE_CONTEXT_DESC_TYPE_UPSCALE, &backend.header};
    d.flags = FFX_UPSCALE_ENABLE_HIGH_DYNAMIC_RANGE | FFX_UPSCALE_ENABLE_DEPTH_INVERTED | FFX_UPSCALE_ENABLE_AUTO_EXPOSURE;
    d.maxRenderSize = {rw,rh};
    d.maxUpscaleSize = {dw,dh};
    const auto rc = e.create(&e.context, &d.header, nullptr);
    if (rc != FFX_API_RETURN_OK) return p.failed("FSR upscaling context creation failed", rc);
    e.sizes = sizes;
    e.identify("AMD FSR upscale");
    p.message = e.label;
    return true;
}

bool FsrBackend::ensureFrameGeneration(uint32_t rw, uint32_t rh, uint32_t dw, uint32_t dh,
                                       DXGI_FORMAT displayFormat, bool invertedDepth) {
    auto& p = *impl_;
    auto& e = p.fg;
    const Sizes sizes{rw,rh,dw,dh};
    if (!e.available || !sizes.valid() || displayFormat != DXGI_FORMAT_R16G16B16A16_FLOAT)
        return p.invalid("Invalid or unavailable FSR frame generation configuration");
    if (e.context && sizes == e.sizes && p.format == displayFormat && p.inverted == invertedDepth) return true;
    e.clearContext();
    p.frameID = 0;
    ffxCreateContextDescFrameGenerationVersion version{};
    version.header.type = FFX_API_CREATE_CONTEXT_DESC_TYPE_FRAMEGENERATION_VERSION;
    version.version = FFX_FRAMEGENERATION_VERSION;
    ffxCreateBackendDX12Desc backend{};
    backend.header = {FFX_API_CREATE_CONTEXT_DESC_TYPE_BACKEND_DX12, &version.header};
    backend.device = p.device;
    ffxCreateContextDescFrameGeneration d{};
    d.header = {FFX_API_CREATE_CONTEXT_DESC_TYPE_FRAMEGENERATION, &backend.header};
    d.flags = FFX_FRAMEGENERATION_ENABLE_HIGH_DYNAMIC_RANGE | (invertedDepth ? FFX_FRAMEGENERATION_ENABLE_DEPTH_INVERTED : 0);
    d.displaySize = {dw,dh};
    d.maxRenderSize = {rw,rh};
    d.backBufferFormat = ffxApiGetSurfaceFormatDX12(displayFormat);
    const auto rc = e.create(&e.context, &d.header, nullptr);
    if (rc != FFX_API_RETURN_OK) return p.failed("FSR frame generation context creation failed", rc);
    p.format = displayFormat;
    p.inverted = invertedDepth;
    e.sizes = sizes;
    e.identify("AMD FSR frame generation");
    p.message = e.label;
    return true;
}

bool FsrBackend::upscale(ID3D12GraphicsCommandList* list, ID3D12Resource* color, ID3D12Resource* depth,
                         ID3D12Resource* motion, ID3D12Resource* output, const FsrFrame& frame) {
    auto& p = *impl_;
    auto& e = p.sr;
    const auto& s = e.sizes;
    if (!list || !e.context || !validCamera(frame) || !texture(color,s.rw,s.rh) || !texture(depth,s.rw,s.rh)
        || !texture(motion,s.rw,s.rh) || !texture(output,s.dw,s.dh,true) || color == output)
        return p.invalid("Invalid FSR upscale input resources or camera");
    ffxDispatchDescUpscale d{};
    d.header.type = FFX_API_DISPATCH_DESC_TYPE_UPSCALE;
    d.commandList = list;
    d.color = ffxApiGetResourceDX12(color);
    d.depth = ffxApiGetResourceDX12(depth);
    d.motionVectors = ffxApiGetResourceDX12(motion);
    d.output = ffxApiGetResourceDX12(output, FFX_API_RESOURCE_STATE_UNORDERED_ACCESS);
    d.renderSize = {s.rw,s.rh};
    d.upscaleSize = {s.dw,s.dh};
    d.reset = e.needsReset || frame.reset;
    d.preExposure = 1.f;
    setCamera(d, frame);
    const auto rc = e.dispatch(&e.context, &d.header);
    e.needsReset = rc != FFX_API_RETURN_OK;
    if (e.needsReset) return p.failed("FSR upscale dispatch failed", rc);
    p.message = e.label;
    return true;
}

bool FsrBackend::interpolate(ID3D12GraphicsCommandList* list, ID3D12Resource* displayColor, ID3D12Resource* depth,
                             ID3D12Resource* motion, ID3D12Resource* output, const FsrFrame& frame, bool& generated) {
    generated = false;
    auto& p = *impl_;
    auto& e = p.fg;
    const auto& s = e.sizes;
    if (!list || !e.context || !validCamera(frame) || !texture(displayColor,s.dw,s.dh) || !texture(depth,s.rw,s.rh)
        || !texture(motion,s.rw,s.rh) || !texture(output,s.dw,s.dh,true) || displayColor == output
        || output->GetDesc().Format != p.format || displayColor->GetDesc().Format != p.format)
        return p.invalid("Invalid FSR frame generation input resources or camera");
    const bool resetHistory = e.needsReset || frame.reset;
    e.needsReset = true; // A failed configuration or dispatch invalidates this history.
    const uint64_t id = ++p.frameID;
    const FfxApiRect2D rect{0,0,static_cast<int32_t>(s.dw),static_cast<int32_t>(s.dh)};
    ffxConfigureDescFrameGeneration config{};
    config.header.type = FFX_API_CONFIGURE_DESC_TYPE_FRAMEGENERATION;
    config.frameID = id;
    config.frameGenerationEnabled = true;
    config.flags = FFX_FRAMEGENERATION_FLAG_NO_SWAPCHAIN_CONTEXT_NOTIFY;
    config.generationRect = rect;
    auto rc = e.configure(&e.context, &config.header);
    if (rc != FFX_API_RETURN_OK) return p.failed("FSR frame generation configure failed", rc);
    ffxDispatchDescFrameGenerationPrepareV2 prep{};
    prep.header.type = FFX_API_DISPATCH_DESC_TYPE_FRAMEGENERATION_PREPARE_V2;
    prep.commandList = list;
    prep.frameID = id;
    prep.renderSize = {s.rw,s.rh};
    prep.depth = ffxApiGetResourceDX12(depth);
    prep.motionVectors = ffxApiGetResourceDX12(motion);
    prep.reset = resetHistory;
    setCamera(prep, frame);
    std::memcpy(prep.cameraPosition,frame.cameraPosition,sizeof(prep.cameraPosition));
    std::memcpy(prep.cameraUp,frame.cameraUp,sizeof(prep.cameraUp));
    std::memcpy(prep.cameraRight,frame.cameraRight,sizeof(prep.cameraRight));
    std::memcpy(prep.cameraForward,frame.cameraForward,sizeof(prep.cameraForward));
    rc = e.dispatch(&e.context, &prep.header);
    if (rc != FFX_API_RETURN_OK) return p.failed("FSR frame generation prepare failed", rc);
    ffxDispatchDescFrameGeneration d{};
    d.header.type = FFX_API_DISPATCH_DESC_TYPE_FRAMEGENERATION;
    d.commandList = list;
    d.presentColor = ffxApiGetResourceDX12(displayColor);
    d.outputs[0] = ffxApiGetResourceDX12(output, FFX_API_RESOURCE_STATE_UNORDERED_ACCESS);
    d.numGeneratedFrames = 1;
    d.frameID = id;
    d.reset = resetHistory;
    d.backbufferTransferFunction = FFX_API_BACKBUFFER_TRANSFER_FUNCTION_SCRGB;
    d.minMaxLuminance[0] = 0.f;
    d.minMaxLuminance[1] = 1000.f;
    d.generationRect = rect;
    rc = e.dispatch(&e.context, &d.header);
    if (rc != FFX_API_RETURN_OK) return p.failed("FSR frame generation dispatch failed", rc);
    e.needsReset = false;
    generated = !resetHistory && d.numGeneratedFrames > 0;
    p.message = e.label;
    return true;
}

void FsrBackend::reset() { impl_->sr.needsReset = impl_->fg.needsReset = true; }

void FsrBackend::shutdown() {
    impl_->fg.close();
    impl_->sr.close();
    impl_->device = nullptr;
    impl_->frameID = 0;
    impl_->message = "FSR shut down";
}

} // namespace reatoon_rtx

