#pragma once
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <wincodec.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mfreadwrite.h>
#include <mferror.h>
#include <codecapi.h>
#include <wrl/client.h>
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <stdexcept>
#include <string>
#include <vector>
#include "rtx_engine.h"
#include "live_view_lut.h"

namespace live {

using Microsoft::WRL::ComPtr;

inline float halfBitsToFloat(uint16_t h) {
    uint32_t sign = uint32_t(h & 0x8000u) << 16u;
    uint32_t exp  = (h >> 10u) & 0x1Fu;
    uint32_t mant = h & 0x03FFu;
    uint32_t f = 0;
    if (exp == 0u) {
        if (mant == 0u) {
            f = sign;
        } else {
            exp = 127u - 14u;
            while ((mant & 0x0400u) == 0u) {
                mant <<= 1u;
                --exp;
            }
            mant &= 0x03FFu;
            f = sign | (exp << 23u) | (mant << 13u);
        }
    } else if (exp == 31u) {
        f = sign | 0x7F800000u | (mant << 13u);
    } else {
        f = sign | ((exp + (127u - 15u)) << 23u) | (mant << 13u);
    }
    float out = 0.0f;
    std::memcpy(&out, &f, 4);
    return out;
}

// Area-weighted box downsample in true Linear HDR float space (exact antialiasing for supersampled renders).
inline void unpackAndResampleHdr(
    const uint16_t* srcRgba16f, uint32_t srcW, uint32_t srcH,
    uint32_t dstW, uint32_t dstH,
    std::vector<float>& outRgba32f
) {
    outRgba32f.resize(size_t(dstW) * dstH * 4u);
    if (srcW == dstW && srcH == dstH) {
        const size_t n = size_t(srcW) * srcH * 4u;
        for (size_t i = 0; i < n; ++i) {
            float v = halfBitsToFloat(srcRgba16f[i]);
            outRgba32f[i] = std::isfinite(v) ? v : 0.0f;
        }
        return;
    }
    const double scaleX = double(srcW) / double(dstW);
    const double scaleY = double(srcH) / double(dstH);
    for (uint32_t y = 0; y < dstH; ++y) {
        const double sy0 = y * scaleY;
        const double sy1 = (y + 1) * scaleY;
        const uint32_t iy0 = (std::min)(srcH - 1u, uint32_t(std::floor(sy0)));
        const uint32_t iy1 = (std::min)(srcH - 1u, uint32_t(std::floor(std::max(sy0, sy1 - 1e-9))));
        for (uint32_t x = 0; x < dstW; ++x) {
            const double sx0 = x * scaleX;
            const double sx1 = (x + 1) * scaleX;
            const uint32_t ix0 = (std::min)(srcW - 1u, uint32_t(std::floor(sx0)));
            const uint32_t ix1 = (std::min)(srcW - 1u, uint32_t(std::floor(std::max(sx0, sx1 - 1e-9))));
            double acc[4] = { 0, 0, 0, 0 };
            double wSum = 0.0;
            for (uint32_t sy = iy0; sy <= iy1; ++sy) {
                const double wy = (std::min)(sy1, double(sy + 1)) - (std::max)(sy0, double(sy));
                if (wy <= 0.0) continue;
                const uint16_t* row = srcRgba16f + size_t(sy) * srcW * 4u;
                for (uint32_t sx = ix0; sx <= ix1; ++sx) {
                    const double wx = (std::min)(sx1, double(sx + 1)) - (std::max)(sx0, double(sx));
                    if (wx <= 0.0) continue;
                    const double w = wx * wy;
                    const uint16_t* px = row + size_t(sx) * 4u;
                    for (int c = 0; c < 4; ++c) {
                        float v = halfBitsToFloat(px[c]);
                        if (std::isfinite(v)) acc[c] += v * w;
                    }
                    wSum += w;
                }
            }
            const double inv = (wSum > 0.0) ? (1.0 / wSum) : 0.0;
            float* dst = outRgba32f.data() + (size_t(y) * dstW + x) * 4u;
            for (int c = 0; c < 4; ++c) dst[c] = float(acc[c] * inv);
        }
    }
}

inline uint8_t linearToSrgbByte(float v) {
    if (!std::isfinite(v) || v <= 0.0f) return 0u;
    if (v >= 1.0f) return 255u;
    float s = (v <= 0.0031308f) ? (v * 12.92f) : (1.055f * std::pow(v, 1.0f / 2.4f) - 0.055f);
    int iv = int(std::clamp(s, 0.0f, 1.0f) * 255.0f + 0.5f);
    return uint8_t(std::clamp(iv, 0, 255));
}

// Converts Linear HDR RGBA float to 8-bit sRGB BGRA (for WIC PNG & Media Foundation H.264).
// When viewLut is provided and enabled, applies Maya's exact active OCIO View Transform 3D LUT.
inline void linearHdrToSrgbBgra8(
    const float* rgba32f, uint32_t w, uint32_t h, bool acescg, std::vector<uint8_t>& outBgra8,
    const ViewLut* viewLut = nullptr
) {
    outBgra8.resize(size_t(w) * h * 4u);
    const size_t count = size_t(w) * h;
    const bool useLut = (viewLut != nullptr) && viewLut->enabled;
    for (size_t i = 0; i < count; ++i) {
        float r = rgba32f[i * 4u + 0u];
        float g = rgba32f[i * 4u + 1u];
        float b = rgba32f[i * 4u + 2u];
        float a = rgba32f[i * 4u + 3u];
        uint8_t* dst = outBgra8.data() + i * 4u;
        if (useLut) {
            float sr = 0.0f, sg = 0.0f, sb = 0.0f;
            evalViewLut(*viewLut, r, g, b, sr, sg, sb);
            dst[0] = uint8_t(std::clamp(int(sb * 255.0f + 0.5f), 0, 255));
            dst[1] = uint8_t(std::clamp(int(sg * 255.0f + 0.5f), 0, 255));
            dst[2] = uint8_t(std::clamp(int(sr * 255.0f + 0.5f), 0, 255));
        } else {
            if (acescg) {
                // Exact ACEScg (AP1) -> Linear sRGB (Rec.709) matrix matching live_display.h
                float sr =  1.70505f * r - 0.62179f * g - 0.08326f * b;
                float sg = -0.13026f * r + 1.14080f * g - 0.01055f * b;
                float sb = -0.02400f * r - 0.12897f * g + 1.15297f * b;
                r = sr; g = sg; b = sb;
            }
            dst[0] = linearToSrgbByte(b);
            dst[1] = linearToSrgbByte(g);
            dst[2] = linearToSrgbByte(r);
        }
        dst[3] = uint8_t(std::clamp(int((std::isfinite(a) ? std::clamp(a, 0.0f, 1.0f) : 1.0f) * 255.0f + 0.5f), 0, 255));
    }
}

struct ComScope {
    bool owned = false;
    ComScope() {
        HRESULT hr = CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
        owned = SUCCEEDED(hr);
    }
    ~ComScope() {
        if (owned) CoUninitialize();
    }
};

// Saves top-down 32bpp BGRA pixels as a standard lossless 8-bit PNG via Windows Imaging Component (WIC).
inline void savePngWic(const std::filesystem::path& path, const uint8_t* bgra8, uint32_t w, uint32_t h) {
    if (!bgra8 || !w || !h) throw std::runtime_error("Invalid PNG buffer");
    std::error_code ec;
    if (!path.parent_path().empty()) std::filesystem::create_directories(path.parent_path(), ec);
    auto tmp = path;
    tmp += L".tmp";

    ComScope com;
    ComPtr<IWICImagingFactory> factory;
    if (FAILED(CoCreateInstance(CLSID_WICImagingFactory, nullptr, CLSCTX_INPROC_SERVER, IID_PPV_ARGS(&factory))))
        throw std::runtime_error("Failed to initialize Windows Imaging Component (WIC)");
    ComPtr<IWICStream> stream;
    if (FAILED(factory->CreateStream(&stream)) ||
        FAILED(stream->InitializeFromFilename(tmp.c_str(), GENERIC_WRITE)))
        throw std::runtime_error("Cannot open output PNG file for writing");
    ComPtr<IWICBitmapEncoder> encoder;
    if (FAILED(factory->CreateEncoder(GUID_ContainerFormatPng, nullptr, &encoder)) ||
        FAILED(encoder->Initialize(stream.Get(), WICBitmapEncoderNoCache)))
        throw std::runtime_error("Failed to initialize PNG encoder");
    ComPtr<IWICBitmapFrameEncode> frame;
    ComPtr<IPropertyBag2> props;
    if (FAILED(encoder->CreateNewFrame(&frame, &props)) || FAILED(frame->Initialize(props.Get())))
        throw std::runtime_error("Failed to create PNG frame");
    if (FAILED(frame->SetSize(w, h)))
        throw std::runtime_error("Failed to set PNG dimensions");
    WICPixelFormatGUID fmt = GUID_WICPixelFormat32bppBGRA;
    if (FAILED(frame->SetPixelFormat(&fmt)))
        throw std::runtime_error("Failed to set PNG pixel format");
    if (FAILED(frame->WritePixels(h, w * 4u, w * h * 4u, const_cast<BYTE*>(bgra8))))
        throw std::runtime_error("Failed to write PNG pixels");
    if (FAILED(frame->Commit()) || FAILED(encoder->Commit()))
        throw std::runtime_error("Failed to finalize PNG file");
    frame.Reset();
    encoder.Reset();
    stream.Reset();

    if (!MoveFileExW(tmp.c_str(), path.c_str(), MOVEFILE_REPLACE_EXISTING)) {
        std::filesystem::remove(tmp, ec);
        throw std::runtime_error("Cannot commit output PNG file");
    }
}

// Writes a standards-compliant OpenEXR 2.0 single-part scanline 16-bit HALF Linear HDR RGBA file.
inline void saveExrHalf(
    const std::filesystem::path& path, const float* linearRgba32f, uint32_t w, uint32_t h, bool acescg
) {
    if (!linearRgba32f || !w || !h) throw std::runtime_error("Invalid EXR buffer");
    std::error_code ec;
    if (!path.parent_path().empty()) std::filesystem::create_directories(path.parent_path(), ec);
    auto tmp = path;
    tmp += L".tmp";

    std::vector<uint8_t> hdr;
    hdr.reserve(512);
    auto pushBytes = [&](const void* p, size_t n) {
        const auto* b = static_cast<const uint8_t*>(p);
        hdr.insert(hdr.end(), b, b + n);
    };
    auto pushU8  = [&](uint8_t v)  { hdr.push_back(v); };
    auto pushI32 = [&](int32_t v)  { pushBytes(&v, 4); };
    auto pushU32 = [&](uint32_t v) { pushBytes(&v, 4); };
    auto pushF32 = [&](float v)    { pushBytes(&v, 4); };
    auto pushStr = [&](const char* s) { pushBytes(s, std::strlen(s) + 1); };
    auto pushAttr = [&](const char* name, const char* type, const std::vector<uint8_t>& val) {
        pushStr(name);
        pushStr(type);
        pushI32(int32_t(val.size()));
        if (!val.empty()) pushBytes(val.data(), val.size());
    };

    // Magic & Version 2 (single-part scanline)
    pushU32(20000630u);
    pushU32(2u);

    // 1. channels (alphabetical order REQUIRED by OpenEXR spec: A, B, G, R)
    {
        std::vector<uint8_t> ch;
        auto addCh = [&](const char* cname) {
            const size_t len = std::strlen(cname) + 1;
            ch.insert(ch.end(), reinterpret_cast<const uint8_t*>(cname), reinterpret_cast<const uint8_t*>(cname) + len);
            int32_t pixelType = 1; // HALF (16-bit float)
            uint8_t pLinear = 0, pad[3] = { 0, 0, 0 };
            int32_t xSamp = 1, ySamp = 1;
            auto ap = [&](const void* p, size_t n) {
                const auto* b = static_cast<const uint8_t*>(p);
                ch.insert(ch.end(), b, b + n);
            };
            ap(&pixelType, 4); ap(&pLinear, 1); ap(pad, 3); ap(&xSamp, 4); ap(&ySamp, 4);
        };
        addCh("A"); addCh("B"); addCh("G"); addCh("R");
        ch.push_back(0);
        pushAttr("channels", "chlist", ch);
    }

    // 2. comments (metadata identifying linear color space)
    {
        const std::string cmt = acescg
            ? "ReaPencil Live Render (Linear ACEScg HDR)"
            : "ReaPencil Live Render (Linear sRGB HDR)";
        std::vector<uint8_t> v(cmt.begin(), cmt.end());
        pushAttr("comments", "string", v);
    }

    // 3. compression = NO_COMPRESSION (0)
    pushAttr("compression", "compression", { 0u });

    // 4. dataWindow & displayWindow = [0, 0, w-1, h-1]
    {
        int32_t box[4] = { 0, 0, int32_t(w) - 1, int32_t(h) - 1 };
        std::vector<uint8_t> v(16);
        std::memcpy(v.data(), box, 16);
        pushAttr("dataWindow", "box2i", v);
        pushAttr("displayWindow", "box2i", v);
    }

    // 5. lineOrder = INCREASING_Y (0)
    pushAttr("lineOrder", "lineOrder", { 0u });

    // 6. pixelAspectRatio = 1.0f
    {
        float one = 1.0f;
        std::vector<uint8_t> v(4);
        std::memcpy(v.data(), &one, 4);
        pushAttr("pixelAspectRatio", "float", v);
    }

    // 7. screenWindowCenter = (0, 0) & screenWindowWidth = 1.0f
    {
        float ctr[2] = { 0.0f, 0.0f };
        std::vector<uint8_t> v(8);
        std::memcpy(v.data(), ctr, 8);
        pushAttr("screenWindowCenter", "v2f", v);
    }
    {
        float one = 1.0f;
        std::vector<uint8_t> v(4);
        std::memcpy(v.data(), &one, 4);
        pushAttr("screenWindowWidth", "float", v);
    }

    // End of header
    pushU8(0u);

    const uint64_t scanlineDataBytes = uint64_t(w) * 4u * 2u;
    const uint64_t scanlineBlockBytes = 8ull + scanlineDataBytes;
    const uint64_t tableOffset = uint64_t(hdr.size());
    const uint64_t firstScanlineOffset = tableOffset + uint64_t(h) * 8ull;

    std::ofstream out(tmp, std::ios::binary | std::ios::trunc);
    if (!out) throw std::runtime_error("Cannot open output EXR file for writing");
    out.write(reinterpret_cast<const char*>(hdr.data()), std::streamsize(hdr.size()));

    std::vector<uint64_t> offsets(h);
    for (uint32_t y = 0; y < h; ++y) {
        offsets[y] = firstScanlineOffset + uint64_t(y) * scanlineBlockBytes;
    }
    out.write(reinterpret_cast<const char*>(offsets.data()), std::streamsize(offsets.size() * 8u));

    // Planar scanlines in alphabetical channel order: A, B, G, R
    std::vector<uint16_t> line(size_t(w) * 4u);
    const int32_t dataSize = int32_t(scanlineDataBytes);
    for (uint32_t y = 0; y < h; ++y) {
        const int32_t yi = int32_t(y);
        out.write(reinterpret_cast<const char*>(&yi), 4);
        out.write(reinterpret_cast<const char*>(&dataSize), 4);
        const float* row = linearRgba32f + size_t(y) * w * 4u;
        uint16_t* chA = line.data() + size_t(w) * 0u;
        uint16_t* chB = line.data() + size_t(w) * 1u;
        uint16_t* chG = line.data() + size_t(w) * 2u;
        uint16_t* chR = line.data() + size_t(w) * 3u;
        for (uint32_t x = 0; x < w; ++x) {
            const float r = std::isfinite(row[x * 4u + 0u]) ? (std::max)(0.0f, row[x * 4u + 0u]) : 0.0f;
            const float g = std::isfinite(row[x * 4u + 1u]) ? (std::max)(0.0f, row[x * 4u + 1u]) : 0.0f;
            const float b = std::isfinite(row[x * 4u + 2u]) ? (std::max)(0.0f, row[x * 4u + 2u]) : 0.0f;
            const float a = std::isfinite(row[x * 4u + 3u]) ? std::clamp(row[x * 4u + 3u], 0.0f, 1.0f) : 1.0f;
            chA[x] = reatoon_rtx::floatToHalfBits(a);
            chB[x] = reatoon_rtx::floatToHalfBits(b);
            chG[x] = reatoon_rtx::floatToHalfBits(g);
            chR[x] = reatoon_rtx::floatToHalfBits(r);
        }
        out.write(reinterpret_cast<const char*>(line.data()), std::streamsize(scanlineDataBytes));
    }
    out.close();
    if (!out) {
        std::filesystem::remove(tmp, ec);
        throw std::runtime_error("Failed writing EXR scanlines");
    }
    if (!MoveFileExW(tmp.c_str(), path.c_str(), MOVEFILE_REPLACE_EXISTING)) {
        std::filesystem::remove(tmp, ec);
        throw std::runtime_error("Cannot commit output EXR file");
    }
}

// Native Windows Media Foundation H.264 MP4 video encoder (zero external ffmpeg dependency).
struct Mp4Writer {
    ComPtr<IMFSinkWriter> writer;
    DWORD streamIndex = 0;
    uint32_t encW = 0, encH = 0;
    uint64_t frameIndex = 0;
    LONGLONG frameDuration = 416667; // 100ns units
    bool mfStarted = false;
    bool comOwned = false;
    std::filesystem::path targetPath;
    std::filesystem::path tempPath;
    std::vector<uint8_t> padded;

    ~Mp4Writer() { close(false); }

    void open(const std::filesystem::path& path, uint32_t width, uint32_t height, double fps) {
        close(false);
        if (width < 16u || height < 16u) throw std::runtime_error("Video resolution too small for MP4");
        // H.264 requires even width and height.
        encW = (width + 1u) & ~1u;
        encH = (height + 1u) & ~1u;
        if (encW > 4096u || encH > 2304u)
            throw std::runtime_error("Windows H.264 MP4 supports up to 4096x2304; use PNG/EXR sequence for higher resolution");

        std::error_code ec;
        if (!path.parent_path().empty()) std::filesystem::create_directories(path.parent_path(), ec);
        targetPath = path;
        tempPath = path;
        tempPath += L".tmp.mp4";
        std::filesystem::remove(tempPath, ec);

        HRESULT hr = CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
        comOwned = SUCCEEDED(hr);
        if (FAILED(MFStartup(MF_VERSION)))
            throw std::runtime_error("Failed to initialize Windows Media Foundation");
        mfStarted = true;

        ComPtr<IMFAttributes> attrs;
        if (FAILED(MFCreateAttributes(&attrs, 2)) ||
            FAILED(attrs->SetGUID(MF_TRANSCODE_CONTAINERTYPE, MFTranscodeContainerType_MPEG4)) ||
            FAILED(attrs->SetUINT32(MF_READWRITE_ENABLE_HARDWARE_TRANSFORMS, TRUE)))
            throw std::runtime_error("Failed to configure MP4 writer attributes");

        if (FAILED(MFCreateSinkWriterFromURL(tempPath.c_str(), nullptr, attrs.Get(), &writer)))
            throw std::runtime_error("Cannot open MP4 output file for encoding");

        const double safeFps = std::clamp(fps, 1.0, 240.0);
        const UINT32 fpsNum = UINT32(std::llround(safeFps * 1000.0));
        const UINT32 fpsDen = 1000u;
        frameDuration = LONGLONG(std::llround(10000000.0 / safeFps));

        // High-quality bitrate scaled by pixel rate (~24 Mbps for 1080p@24fps, up to 60 Mbps for 4K)
        const double pxPerSec = double(encW) * double(encH) * safeFps;
        const UINT32 bitrate = UINT32(std::clamp(pxPerSec * 0.48, 8000000.0, 60000000.0));

        ComPtr<IMFMediaType> outType;
        if (FAILED(MFCreateMediaType(&outType)) ||
            FAILED(outType->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video)) ||
            FAILED(outType->SetGUID(MF_MT_SUBTYPE, MFVideoFormat_H264)) ||
            FAILED(outType->SetUINT32(MF_MT_AVG_BITRATE, bitrate)) ||
            FAILED(outType->SetUINT32(MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive)) ||
            FAILED(outType->SetUINT32(MF_MT_MPEG2_PROFILE, eAVEncH264VProfile_High)) ||
            FAILED(MFSetAttributeSize(outType.Get(), MF_MT_FRAME_SIZE, encW, encH)) ||
            FAILED(MFSetAttributeRatio(outType.Get(), MF_MT_FRAME_RATE, fpsNum, fpsDen)) ||
            FAILED(MFSetAttributeRatio(outType.Get(), MF_MT_PIXEL_ASPECT_RATIO, 1, 1)) ||
            FAILED(writer->AddStream(outType.Get(), &streamIndex)))
            throw std::runtime_error("Failed to configure H.264 output stream");

        ComPtr<IMFMediaType> inType;
        if (FAILED(MFCreateMediaType(&inType)) ||
            FAILED(inType->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video)) ||
            FAILED(inType->SetGUID(MF_MT_SUBTYPE, MFVideoFormat_RGB32)) ||
            FAILED(inType->SetUINT32(MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive)) ||
            FAILED(inType->SetUINT32(MF_MT_DEFAULT_STRIDE, UINT32(encW * 4u))) ||
            FAILED(MFSetAttributeSize(inType.Get(), MF_MT_FRAME_SIZE, encW, encH)) ||
            FAILED(MFSetAttributeRatio(inType.Get(), MF_MT_FRAME_RATE, fpsNum, fpsDen)) ||
            FAILED(MFSetAttributeRatio(inType.Get(), MF_MT_PIXEL_ASPECT_RATIO, 1, 1)) ||
            FAILED(writer->SetInputMediaType(streamIndex, inType.Get(), nullptr)))
            throw std::runtime_error("Failed to configure RGB32 input stream for MP4");

        if (FAILED(writer->BeginWriting()))
            throw std::runtime_error("Failed to start MP4 encoding");
        frameIndex = 0;
    }

    void writeFrame(const uint8_t* bgra8, uint32_t srcW, uint32_t srcH) {
        if (!writer || !bgra8) throw std::runtime_error("MP4 writer not open");
        const uint8_t* src = bgra8;
        const size_t dstRowBytes = size_t(encW) * 4u;
        const size_t totalBytes = dstRowBytes * encH;

        if (srcW != encW || srcH != encH) {
            padded.resize(totalBytes);
            for (uint32_t y = 0; y < encH; ++y) {
                uint32_t sy = (std::min)(srcH - 1u, y);
                const uint8_t* srow = bgra8 + size_t(sy) * srcW * 4u;
                uint8_t* drow = padded.data() + size_t(y) * dstRowBytes;
                uint32_t copyW = (std::min)(srcW, encW);
                std::memcpy(drow, srow, size_t(copyW) * 4u);
                for (uint32_t x = copyW; x < encW; ++x) {
                    std::memcpy(drow + size_t(x) * 4u, srow + size_t(srcW - 1u) * 4u, 4u);
                }
            }
            src = padded.data();
        }

        ComPtr<IMFMediaBuffer> buf;
        if (FAILED(MFCreateMemoryBuffer(DWORD(totalBytes), &buf)))
            throw std::runtime_error("Failed to allocate MP4 frame buffer");
        BYTE* dst = nullptr;
        if (FAILED(buf->Lock(&dst, nullptr, nullptr)))
            throw std::runtime_error("Failed to lock MP4 frame buffer");
        // MFVideoFormat_RGB32 with positive stride = top-down BGRA (matches bgra8 directly).
        std::memcpy(dst, src, totalBytes);
        buf->Unlock();
        buf->SetCurrentLength(DWORD(totalBytes));

        ComPtr<IMFSample> sample;
        if (FAILED(MFCreateSample(&sample)) ||
            FAILED(sample->AddBuffer(buf.Get())) ||
            FAILED(sample->SetSampleTime(LONGLONG(frameIndex) * frameDuration)) ||
            FAILED(sample->SetSampleDuration(frameDuration)) ||
            FAILED(writer->WriteSample(streamIndex, sample.Get())))
            throw std::runtime_error("Failed to encode MP4 video frame");
        ++frameIndex;
    }

    void close(bool commit) {
        std::error_code ec;
        bool finalized = false;
        if (writer) {
            if (commit && frameIndex > 0) {
                finalized = SUCCEEDED(writer->Finalize());
            }
            writer.Reset();
        }
        if (mfStarted) {
            MFShutdown();
            mfStarted = false;
        }
        if (comOwned) {
            CoUninitialize();
            comOwned = false;
        }
        if (!tempPath.empty()) {
            if (commit && finalized) {
                if (!MoveFileExW(tempPath.c_str(), targetPath.c_str(), MOVEFILE_REPLACE_EXISTING)) {
                    std::filesystem::remove(tempPath, ec);
                    throw std::runtime_error("Cannot commit finalized MP4 file");
                }
            } else {
                std::filesystem::remove(tempPath, ec);
            }
            tempPath.clear();
        }
    }
};

} // namespace live
