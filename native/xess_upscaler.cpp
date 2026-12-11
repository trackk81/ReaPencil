#include "xess_upscaler.h"
#include <windows.h>
#include <d3d12.h>
#include <wrl/client.h>
#include <xess/xess_d3d12.h>
#include <filesystem>
#include <vector>

namespace reatoon_rtx {
namespace {
// Locate Intel's runtime alongside the module containing this integration.
// Maya's working directory can change with each scene.
int moduleAnchor;

std::filesystem::path runtimePath() {
    HMODULE owner = nullptr;
    if (!GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS |
                            GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                            reinterpret_cast<LPCWSTR>(&moduleAnchor), &owner)) return {};
    std::vector<wchar_t> path(512);
    for (;;) {
        DWORD size = GetModuleFileNameW(owner, path.data(), static_cast<DWORD>(path.size()));
        if (!size) return {};
        if (size < path.size())
            return std::filesystem::path(path.data(), path.data() + size).parent_path() / L"libxess.dll";
        path.resize(path.size() * 2);
    }
}

bool isTextureSize(ID3D12Resource* texture, const xess_2d_t& size) {
    if (!texture) return false;
    const auto desc = texture->GetDesc();
    return desc.Dimension == D3D12_RESOURCE_DIMENSION_TEXTURE2D &&
           desc.Width == size.x && desc.Height == size.y;
}
}

struct XessUpscaler::Impl {
    Microsoft::WRL::ComPtr<ID3D12Device> device;
    HMODULE library = nullptr;
    xess_context_handle_t context = nullptr;
    decltype(&xessD3D12CreateContext) create = nullptr;
    decltype(&xessGetOptimalInputResolution) resolution = nullptr;
    decltype(&xessD3D12Init) init = nullptr;
    decltype(&xessD3D12Execute) dispatch = nullptr;
    decltype(&xessDestroyContext) destroy = nullptr;
    xess_2d_t inputSize{}, outputSize{};
    uint32_t qualityMode = 0;
    bool resetPending = true;
    std::string message = "XeSS-SR has not been initialized";

    bool check(xess_result_t result, const char* operation) {
        if (result >= XESS_RESULT_SUCCESS) return true;
        message = std::string(operation) + " failed (Intel XeSS result " + std::to_string(result) + ")";
        return false;
    }

    template<class Fn>
    bool load(Fn& function, const char* name) {
        function = reinterpret_cast<Fn>(GetProcAddress(library, name));
        if (function) return true;
        message = std::string("libxess.dll is missing ") + name;
        return false;
    }
};

XessUpscaler::XessUpscaler() : impl_(std::make_unique<Impl>()) {}
XessUpscaler::~XessUpscaler() { shutdown(); }

void XessUpscaler::shutdown() {
    auto& s = *impl_;
    if (s.context) s.destroy(s.context);
    s.context = nullptr;
    if (s.library) FreeLibrary(s.library);
    s.library = nullptr;
    s.device.Reset();
    s.qualityMode = 0;
    s.resetPending = true;
}

bool XessUpscaler::initialize(ID3D12Device* device) {
    auto& s = *impl_;
    if (!device) { s.message = "XeSS-SR requires a D3D12 device"; return false; }
    if (s.device.Get() == device) return s.context != nullptr;
    shutdown();
    s.device = device;
    const auto path = runtimePath();
    if (!path.empty()) {
        s.library = LoadLibraryExW(path.c_str(), nullptr,
                                   LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_DEFAULT_DIRS);
    }
    if (!s.library) {
        s.message = "Could not load libxess.dll beside the renderer (Windows error " +
                    std::to_string(GetLastError()) + ")";
        return false;
    }
    if (!s.load(s.create, "xessD3D12CreateContext") ||
        !s.load(s.resolution, "xessGetOptimalInputResolution") ||
        !s.load(s.init, "xessD3D12Init") || !s.load(s.dispatch, "xessD3D12Execute") ||
        !s.load(s.destroy, "xessDestroyContext")) return false;
    xess_context_handle_t created = nullptr;
    if (!s.check(s.create(device, &created), "xessD3D12CreateContext")) return false;
    s.context = created;
    s.message = "Intel XeSS-SR device ready";
    return true;
}

bool XessUpscaler::configure(uint32_t outputW, uint32_t outputH, uint32_t qualityMode,
                             uint32_t& inputW, uint32_t& inputH) {
    auto& s = *impl_;
    inputW = inputH = 0;
    if (!s.context) return false;
    constexpr xess_quality_settings_t levels[] = {
        XESS_QUALITY_SETTING_AA, XESS_QUALITY_SETTING_QUALITY, XESS_QUALITY_SETTING_BALANCED,
        XESS_QUALITY_SETTING_PERFORMANCE, XESS_QUALITY_SETTING_ULTRA_PERFORMANCE
    };
    if (!outputW || !outputH || qualityMode < 1 || qualityMode > 5) {
        s.message = "Invalid XeSS-SR output dimensions or quality mode";
        return false;
    }
    if (s.qualityMode != qualityMode || s.outputSize.x != outputW || s.outputSize.y != outputH) {
        xess_d3d12_init_params_t config{};
        config.outputResolution = {outputW, outputH};
        config.qualitySetting = levels[qualityMode - 1];
        config.initFlags = XESS_INIT_FLAG_INVERTED_DEPTH;
        xess_2d_t optimal{}, minimum{}, maximum{};
        if (!s.check(s.resolution(s.context, &config.outputResolution, config.qualitySetting,
                                  &optimal, &minimum, &maximum), "xessGetOptimalInputResolution"))
            return false;
        if (!s.check(s.init(s.context, &config), "xessD3D12Init")) {
            s.qualityMode = 0;
            return false;
        }
        s.outputSize = config.outputResolution;
        s.inputSize = optimal;
        s.qualityMode = qualityMode;
        s.resetPending = true;
        s.message = "Intel XeSS-SR configured";
    }
    inputW = s.inputSize.x;
    inputH = s.inputSize.y;
    return true;
}

bool XessUpscaler::execute(ID3D12GraphicsCommandList* cmd, ID3D12Resource* inputColor,
                           ID3D12Resource* motion, ID3D12Resource* reversedDepth,
                           ID3D12Resource* output, float jitterX, float jitterY, bool reset) {
    auto& s = *impl_;
    if (!cmd || !s.qualityMode || !isTextureSize(inputColor, s.inputSize) ||
        !isTextureSize(motion, s.inputSize) || !isTextureSize(reversedDepth, s.inputSize) ||
        !isTextureSize(output, s.outputSize)) {
        s.message = "XeSS-SR input or output textures do not match the configured resolution";
        return false;
    }
    xess_d3d12_execute_params_t args{};
    args.pColorTexture = inputColor;
    args.pVelocityTexture = motion;
    args.pDepthTexture = reversedDepth;
    args.pOutputTexture = output;
    args.inputWidth = s.inputSize.x;
    args.inputHeight = s.inputSize.y;
    args.exposureScale = 1.0f;
    // The ray tracer shifts sample locations inside the texture. Intel's
    // offsets describe the opposite displacement of the projected geometry.
    args.jitterOffsetX = -jitterX;
    args.jitterOffsetY = -jitterY;
    args.resetHistory = reset || s.resetPending;
    if (!s.check(s.dispatch(s.context, cmd, &args), "xessD3D12Execute")) {
        s.resetPending = true;
        return false;
    }
    s.resetPending = false;
    s.message = "Intel XeSS-SR active";
    return true;
}

const std::string& XessUpscaler::status() const { return impl_->message; }
}
