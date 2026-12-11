#pragma once

#include <d3d12.h>
#include <cstdint>
#include <memory>
#include <string>

namespace reatoon_rtx {

struct FsrFrame {
    float jitterX = 0.f, jitterY = 0.f;  // Projection jitter in render pixels (inverse of sampling displacement).
    float motionScaleX = 1.f, motionScaleY = 1.f; // Current-to-previous displacement in texture pixel coordinates.
    float deltaMs = 16.667f;
    float nearPlane = .1f, farPlane = 10000.f, verticalFov = 1.f;
    float metersPerUnit = .01f; // Maya internal units are centimeters.
    float cameraPosition[3] = {};
    float cameraUp[3] = {0,1,0}, cameraRight[3] = {1,0,0}, cameraForward[3] = {0,0,-1};
    bool reset = false;
};

// The render thread owns this object. Flush GPU work before changing sizes/device or destroying.
// Inputs are NON_PIXEL_SHADER_RESOURCE, outputs are UNORDERED_ACCESS. The SDK restores resource
// states but changes bound descriptor heaps/pipeline. Rebind application state after dispatch.
class FsrBackend {
public:
    FsrBackend();
    ~FsrBackend();
    FsrBackend(const FsrBackend&) = delete;
    FsrBackend& operator=(const FsrBackend&) = delete;

    bool initialize(ID3D12Device* device, const std::wstring& pluginDirectory);
    bool upscaleAvailable() const;
    bool frameGenerationAvailable() const;
    bool ensureUpscale(uint32_t renderW, uint32_t renderH, uint32_t displayW, uint32_t displayH);
    bool ensureFrameGeneration(uint32_t renderW, uint32_t renderH, uint32_t displayW, uint32_t displayH,
                               DXGI_FORMAT displayFormat, bool invertedDepth = true);
    bool upscale(ID3D12GraphicsCommandList* list, ID3D12Resource* color, ID3D12Resource* depth,
                 ID3D12Resource* motion, ID3D12Resource* output, const FsrFrame& frame);
    bool interpolate(ID3D12GraphicsCommandList* list, ID3D12Resource* displayColor, ID3D12Resource* depth,
                     ID3D12Resource* motion, ID3D12Resource* output, const FsrFrame& frame, bool& generated);
    void reset(); // Marks both histories invalid without destroying in-flight resources.
    void shutdown();
    const std::string& status() const;

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

} // namespace reatoon_rtx

