#pragma once
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <vector>

namespace live {

static constexpr uint32_t kViewLutMagic = 0x54554C56u; // "VLUT"
static constexpr uint32_t kViewLutVersion = 1u;
static constexpr uint32_t kViewLutDefaultSize = 33u;
static constexpr float kViewLutDefaultK = 0.006f;
static constexpr float kViewLutDefaultMax = 64.0f;

struct ViewLut {
    bool enabled = false;
    uint32_t size = 0;
    float shaperK = kViewLutDefaultK;
    float shaperMax = kViewLutDefaultMax;
    float invLogDen = 0.0f;
    std::vector<float> rgba; // size^3 * 4 floats: [b * size * size + g * size + r] -> display-encoded sRGB [0..1]
};

inline float viewLutComputeInvLogDen(float shaperK, float shaperMax) {
    const double k = (shaperK > 1e-7f) ? double(shaperK) : double(kViewLutDefaultK);
    const double m = (shaperMax > float(k)) ? double(shaperMax) : double(kViewLutDefaultMax);
    return float(1.0 / std::log2(1.0 + m / k));
}

inline float viewLutShaperForward(float v, float shaperK, float invLogDen) {
    if (!std::isfinite(v) || v <= 0.0f) return 0.0f;
    const float u = std::log2(1.0f + v / shaperK) * invLogDen;
    return std::clamp(u, 0.0f, 1.0f);
}

inline float viewLutShaperInverse(float u, float shaperK, float shaperMax) {
    const double uu = std::clamp(double(u), 0.0, 1.0);
    const double k = double(shaperK);
    const double m = double(shaperMax);
    return float(k * (std::pow(1.0 + m / k, uu) - 1.0));
}

// Evaluates display-encoded sRGB [0..1] via exact trilinear interpolation in shaper space.
// Matches HLSL applyViewLut() in live_display.h identically.
inline void evalViewLut(const ViewLut& lut, float r, float g, float b, float& outR, float& outG, float& outB) {
    if (!lut.enabled || lut.size < 2u || lut.rgba.size() < size_t(lut.size) * lut.size * lut.size * 4u) {
        outR = std::clamp(std::isfinite(r) ? r : 0.0f, 0.0f, 1.0f);
        outG = std::clamp(std::isfinite(g) ? g : 0.0f, 0.0f, 1.0f);
        outB = std::clamp(std::isfinite(b) ? b : 0.0f, 0.0f, 1.0f);
        return;
    }
    const uint32_t n = lut.size;
    const float scale = float(n - 1u);
    const float pr = viewLutShaperForward(r, lut.shaperK, lut.invLogDen) * scale;
    const float pg = viewLutShaperForward(g, lut.shaperK, lut.invLogDen) * scale;
    const float pb = viewLutShaperForward(b, lut.shaperK, lut.invLogDen) * scale;

    const uint32_t r0 = (std::min)(n - 2u, uint32_t(std::floor(pr)));
    const uint32_t g0 = (std::min)(n - 2u, uint32_t(std::floor(pg)));
    const uint32_t b0 = (std::min)(n - 2u, uint32_t(std::floor(pb)));
    const float fr = pr - float(r0);
    const float fg = pg - float(g0);
    const float fb = pb - float(b0);

    const size_t nn = size_t(n) * n;
    const size_t base0 = size_t(b0) * nn + size_t(g0) * n + size_t(r0);
    const float* d = lut.rgba.data();
    const float* p000 = d + (base0) * 4u;
    const float* p100 = d + (base0 + 1u) * 4u;
    const float* p010 = d + (base0 + n) * 4u;
    const float* p110 = d + (base0 + n + 1u) * 4u;
    const float* p001 = d + (base0 + nn) * 4u;
    const float* p101 = d + (base0 + nn + 1u) * 4u;
    const float* p011 = d + (base0 + nn + n) * 4u;
    const float* p111 = d + (base0 + nn + n + 1u) * 4u;

    float res[3];
    for (int ch = 0; ch < 3; ++ch) {
        const float c00 = p000[ch] + (p100[ch] - p000[ch]) * fr;
        const float c10 = p010[ch] + (p110[ch] - p010[ch]) * fr;
        const float c01 = p001[ch] + (p101[ch] - p001[ch]) * fr;
        const float c11 = p011[ch] + (p111[ch] - p011[ch]) * fr;
        const float c0 = c00 + (c10 - c00) * fg;
        const float c1 = c01 + (c11 - c01) * fg;
        const float v = c0 + (c1 - c0) * fb;
        res[ch] = std::isfinite(v) ? std::clamp(v, 0.0f, 1.0f) : 0.0f;
    }
    outR = res[0];
    outG = res[1];
    outB = res[2];
}

inline bool loadViewLutFile(const std::filesystem::path& path, ViewLut& out) {
    out = ViewLut{};
    std::ifstream in(path, std::ios::binary);
    if (!in) return false;
    struct Header {
        uint32_t magic;
        uint32_t version;
        uint32_t enabled;
        uint32_t size;
        float shaperK;
        float shaperMax;
    } hdr{};
    if (!in.read(reinterpret_cast<char*>(&hdr), sizeof(hdr))) return false;
    if (hdr.magic != kViewLutMagic || hdr.version != kViewLutVersion) return false;
    if (!hdr.enabled) {
        out.enabled = false;
        return true;
    }
    if (hdr.size < 2u || hdr.size > 65u) return false;
    if (!std::isfinite(hdr.shaperK) || hdr.shaperK <= 1e-7f ||
        !std::isfinite(hdr.shaperMax) || hdr.shaperMax <= hdr.shaperK) return false;

    const size_t count = size_t(hdr.size) * hdr.size * hdr.size * 4u;
    std::vector<float> data(count);
    if (!in.read(reinterpret_cast<char*>(data.data()), std::streamsize(count * sizeof(float)))) return false;

    out.enabled = true;
    out.size = hdr.size;
    out.shaperK = hdr.shaperK;
    out.shaperMax = hdr.shaperMax;
    out.invLogDen = viewLutComputeInvLogDen(hdr.shaperK, hdr.shaperMax);
    out.rgba = std::move(data);
    return true;
}

} // namespace live
