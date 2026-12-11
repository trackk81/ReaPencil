#pragma once

#include <cstdint>
#include <memory>
#include <string>

struct ID3D12Device;
struct ID3D12GraphicsCommandList;
struct ID3D12Resource;

namespace reatoon_rtx {

class XessUpscaler {
public:
    XessUpscaler();
    ~XessUpscaler();
    XessUpscaler(const XessUpscaler&) = delete;
    XessUpscaler& operator=(const XessUpscaler&) = delete;

    bool initialize(ID3D12Device* device);
    // Wait for earlier XeSS submissions before changing device, size or quality.
    // Modes match the viewport: AA, quality, balanced, performance, ultra performance.
    bool configure(uint32_t outputW, uint32_t outputH, uint32_t qualityMode,
                   uint32_t& inputW, uint32_t& inputH);
    // Inputs are render-sized NON_PIXEL_SHADER_RESOURCE textures. Motion is
    // previous minus current in texture pixels; depth is reversed Z. The
    // display-sized output must be in UNORDERED_ACCESS. Pass ray sample jitter.
    bool execute(ID3D12GraphicsCommandList* cmd, ID3D12Resource* inputColor,
                 ID3D12Resource* motion, ID3D12Resource* reversedDepth,
                 ID3D12Resource* output, float jitterX, float jitterY, bool reset);
    void shutdown();
    const std::string& status() const;

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

}
