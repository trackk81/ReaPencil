#pragma once
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <commdlg.h>
#include <shellapi.h>
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <filesystem>
#include <functional>
#include <iomanip>
#include <sstream>
#include <string>
#include <tuple>
#include <vector>
#include "live_settings.h"

namespace live {

struct MayaRenderDefaults {
    uint32_t width = 1920;
    uint32_t height = 1080;
    bool animation = false;
    int start = 1;
    int end = 1;
    int padding = 4;
    std::wstring dir;
    std::wstring prefix = L"ReaPencil";
    bool valid = false;
};

inline MayaRenderDefaults loadMayaRenderDefaults(const std::filesystem::path& sessionDir, uint32_t fallbackW, uint32_t fallbackH, int cachedFirst, int cachedLast) {
    MayaRenderDefaults d{};
    d.width = fallbackW;
    d.height = fallbackH;
    d.start = cachedFirst;
    d.end = cachedLast;
    wchar_t docBuf[32768] = {};
    if (GetEnvironmentVariableW(L"USERPROFILE", docBuf, 32768) > 0) {
        d.dir = (std::filesystem::path(docBuf) / L"Documents").wstring();
    }
    auto path = sessionDir / L"renderDefaults";
    HANDLE h = CreateFileW(path.c_str(), GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (h == INVALID_HANDLE_VALUE) return d;
    std::string text;
    char buf[4096];
    DWORD n = 0;
    while (ReadFile(h, buf, sizeof(buf), &n, nullptr) && n > 0) {
        text.append(buf, n);
        if (text.size() > 65536) break;
    }
    CloseHandle(h);
    std::istringstream in(text);
    std::string line;
    while (std::getline(in, line)) {
        if (!line.empty() && line.back() == '\r') line.pop_back();
        auto sp = line.find(' ');
        if (sp == std::string::npos) continue;
        std::string key = line.substr(0, sp);
        std::string val = line.substr(sp + 1);
        try {
            if (key == "width") d.width = std::clamp(uint32_t(std::stoul(val)), 16u, 8192u);
            else if (key == "height") d.height = std::clamp(uint32_t(std::stoul(val)), 16u, 8192u);
            else if (key == "animation") d.animation = (std::stoi(val) != 0);
            else if (key == "start") d.start = std::stoi(val);
            else if (key == "end") d.end = std::stoi(val);
            else if (key == "padding") d.padding = std::clamp(std::stoi(val), 1, 8);
            else if (key == "dir" && !val.empty()) d.dir = utf8ToWideSettings(val);
            else if (key == "prefix" && !val.empty()) d.prefix = utf8ToWideSettings(val);
        } catch (...) {}
    }
    if (d.end < d.start) std::swap(d.start, d.end);
    d.valid = true;
    return d;
}

struct RenderJobConfig {
    uint32_t preset = 2;          // 0=Preview, 1=High, 2=Final, 3=Ultra
    uint32_t spp = 128;           // 4, 16, 32, 64, 128, 256, 512
    uint32_t scalePct = 100;      // 100 or 150
    uint32_t denoiseMode = 2;     // 0=Off, 1=GPU A-Trous, 2=OIDN High, 3=DLSS-RR
    float fireflyClamp = 8.0f;    // 0=Off, 12, 8, 4
    uint32_t outputMode = 0;      // 0=Current Frame, 1=Frame Range
    uint32_t format = 0;          // 0=PNG, 1=EXR (HDR), 2=MP4 (H.264)
    uint32_t resMode = 0;         // 0=Maya Render Settings, 1=Viewer, 2=Custom
    uint32_t width = 1920;
    uint32_t height = 1080;
    int startFrame = 1;
    int endFrame = 1;
    int padding = 4;
    std::wstring outputPath;
};

inline void applyRenderPreset(RenderJobConfig& cfg, uint32_t preset, bool dlssRrAvailable) {
    cfg.preset = (std::min)(preset, 3u);
    switch (cfg.preset) {
        case 0u: // Preview (fast temporal DLSS-RR or GPU)
            cfg.spp = 8u;
            cfg.scalePct = 100u;
            cfg.denoiseMode = dlssRrAvailable ? 3u : 2u;
            cfg.fireflyClamp = 12.0f;
            break;
        case 1u: // High
            cfg.spp = 32u;
            cfg.scalePct = 100u;
            cfg.denoiseMode = 2u;
            cfg.fireflyClamp = 12.0f;
            break;
        case 2u: // Final
            cfg.spp = 128u;
            cfg.scalePct = 100u;
            cfg.denoiseMode = 2u;
            cfg.fireflyClamp = 8.0f;
            break;
        case 3u: // Ultra
            cfg.spp = 256u;
            cfg.scalePct = 150u;
            cfg.denoiseMode = 2u;
            cfg.fireflyClamp = 8.0f;
            break;
    }
}

inline std::wstring formatExtensionForJob(uint32_t format) {
    if (format == 1u) return L".exr";
    if (format == 2u) return L".mp4";
    return L".png";
}

inline std::wstring replaceOutputExtension(const std::wstring& pathStr, uint32_t format) {
    std::filesystem::path p(pathStr);
    if (p.empty()) p = L"ReaPencil";
    p.replace_extension(formatExtensionForJob(format));
    return p.wstring();
}

inline std::filesystem::path buildFrameOutputPath(const std::wstring& basePath, int frame, int padding, uint32_t outputMode, uint32_t format) {
    std::filesystem::path p(replaceOutputExtension(basePath, format));
    if (outputMode == 0u || format == 2u) return p;
    std::wostringstream num;
    if (frame < 0) num << L'-' << std::setw(padding) << std::setfill(L'0') << (-frame);
    else num << std::setw(padding) << std::setfill(L'0') << frame;
    std::wstring stem = p.stem().wstring();
    std::wstring ext = p.extension().wstring();
    return p.parent_path() / (stem + L"." + num.str() + ext);
}

inline void resolveRenderInternalSize(uint32_t outW, uint32_t outH, uint32_t scalePct, uint32_t& intW, uint32_t& intH) {
    outW = std::clamp(outW, 16u, 8192u);
    outH = std::clamp(outH, 16u, 8192u);
    if (scalePct <= 100u) {
        intW = outW;
        intH = outH;
        return;
    }
    const double mult = double(scalePct) / 100.0;
    double rw = std::round(double(outW) * mult);
    double rh = std::round(double(outH) * mult);
    // Guard GPU VRAM on very large resolutions (cap supersampled side at 4096 keeping exact aspect)
    const double cap = 4096.0;
    if (rw > cap || rh > cap) {
        double k = (std::min)(cap / rw, cap / rh);
        rw = (std::max)(double(outW), std::floor(rw * k));
        rh = (std::max)(double(outH), std::floor(rh * k));
    }
    intW = (std::max)(16u, uint32_t(rw));
    intH = (std::max)(16u, uint32_t(rh));
}

struct RenderProgressState {
    bool active = false;
    bool cancelRequested = false;
    bool failed = false;
    bool completed = false;
    int frameIndex = 0;
    int totalFrames = 1;
    int timelineFrame = 1;
    uint32_t doneSpp = 0;
    uint32_t targetSpp = 128;
    double fraction = 0.0;
    std::wstring statusLine;
    std::wstring detailLine;
    std::filesystem::path lastWrittenFile;
};

struct RenderWindow {
    static constexpr int kWidth = 524;
    static constexpr int kHeight = 640;

    static constexpr int kIdEditW = 201;
    static constexpr int kIdEditH = 202;
    static constexpr int kIdEditStart = 203;
    static constexpr int kIdEditEnd = 204;
    static constexpr int kIdEditPath = 205;

    enum class ActionKind {
        Preset,
        Spp,
        Scale,
        Clamp,
        Denoise,
        OutputMode,
        Format,
        ResMode,
        Browse,
        OpenFolder,
        StartOrCancel
    };

    struct Pill {
        RECT rect{};
        std::wstring label;
        ActionKind kind = ActionKind::Preset;
        uint32_t value = 0;
        bool selected = false;
        bool enabled = true;
        bool primary = false;
        bool danger = false;
    };

    HWND hwnd = nullptr;
    HWND owner = nullptr;
    HWND editW = nullptr, editH = nullptr, editStart = nullptr, editEnd = nullptr, editPath = nullptr;
    HFONT editFont = nullptr;
    HBRUSH editBrush = nullptr;
    HBRUSH editDisBrush = nullptr;

    RenderJobConfig config{};
    MayaRenderDefaults mayaDefaults{};
    RenderProgressState progress{};
    const RenderRuntimeInfo* rtInfo = nullptr;
    uint32_t viewerW = 1280, viewerH = 720;
    int cachedFirst = 1, cachedLast = 1;
    double sceneFps = 24.0;
    bool userEditedRes = false;
    bool userEditedRange = false;
    bool userEditedPath = false;
    bool suppressEditNotify = false;

    std::function<void()> onStartRender;
    std::function<void()> onCancelRender;
    std::vector<Pill> pills;
    int hoverIndex = -1;
    bool trackingMouse = false;

    bool isVisible() const { return hwnd && IsWindowVisible(hwnd); }

    void clampRangeToCache(int& s, int& e) const {
        if (e < s) std::swap(s, e);
        if (e < cachedFirst || s > cachedLast) {
            s = cachedFirst;
            e = cachedLast;
        } else {
            s = std::clamp(s, cachedFirst, cachedLast);
            e = std::clamp(e, cachedFirst, cachedLast);
        }
    }

    void initDefaults(const MayaRenderDefaults& md, uint32_t vw, uint32_t vh, int firstFrame, int lastFrame, double fps, const RenderRuntimeInfo* info) {
        mayaDefaults = md;
        viewerW = vw;
        viewerH = vh;
        cachedFirst = firstFrame;
        cachedLast = lastFrame;
        sceneFps = fps;
        rtInfo = info;

        applyRenderPreset(config, 2u, info && info->dlssRrAvailable);
        config.resMode = 0u;
        config.width = md.width;
        config.height = md.height;
        config.padding = md.padding;
        config.outputMode = (md.animation && lastFrame > firstFrame) ? 1u : 0u;
        config.format = (config.outputMode == 1u) ? 2u : 0u; // MP4 for animation range, PNG for single frame
        config.startFrame = md.start;
        config.endFrame = md.end;
        clampRangeToCache(config.startFrame, config.endFrame);
        std::filesystem::path baseDir = md.dir.empty() ? std::filesystem::current_path() : std::filesystem::path(md.dir);
        config.outputPath = (baseDir / (md.prefix + formatExtensionForJob(config.format))).wstring();
        resetReadyMessage();
    }

    void syncMayaDefaults(const MayaRenderDefaults& md) {
        mayaDefaults = md;
        if (!userEditedRes && config.resMode == 0u) {
            config.width = md.width;
            config.height = md.height;
        }
        if (!userEditedRange) {
            int s = md.start, e = md.end;
            clampRangeToCache(s, e);
            config.startFrame = s;
            config.endFrame = e;
            config.padding = md.padding;
        }
        if (!userEditedPath) {
            std::filesystem::path baseDir = md.dir.empty() ? std::filesystem::current_path() : std::filesystem::path(md.dir);
            config.outputPath = (baseDir / (md.prefix + formatExtensionForJob(config.format))).wstring();
        }
        syncControlsFromConfig();
        if (!progress.active) {
            resetReadyMessage();
            refresh();
        }
    }

    void resetReadyMessage() {
        static const wchar_t* kPresets[] = { L"Preview", L"High", L"Final", L"Ultra" };
        static const wchar_t* kDenoise[] = { L"Off", L"GPU A-Trous", L"OIDN High", L"DLSS-RR" };
        std::wostringstream ss;
        ss << L"Ready  —  " << kPresets[(std::min)(config.preset, 3u)]
           << L" · " << config.spp << L" SPP · " << config.width << L"x" << config.height;
        if (config.scalePct > 100u) ss << L" (" << config.scalePct << L"% SSAA)";
        ss << L" · " << kDenoise[(std::min)(config.denoiseMode, 3u)];
        progress.statusLine = ss.str();
        if (!progress.completed && !progress.failed) {
            if (config.outputMode == 1u) {
                int cnt = (std::max)(1, config.endFrame - config.startFrame + 1);
                progress.detailLine = L"Range " + std::to_wstring(config.startFrame) + L".." + std::to_wstring(config.endFrame)
                                    + L" (" + std::to_wstring(cnt) + L" frames @ " + std::to_wstring(int(sceneFps + 0.5)) + L" fps)";
            } else {
                progress.detailLine = L"Current frame export (" + std::wstring(config.format == 1u ? L"16-bit Half Linear HDR EXR" : L"8-bit sRGB PNG") + L")";
            }
        }
    }

    void create(HINSTANCE app, HWND parent, std::function<void()> startCb, std::function<void()> cancelCb) {
        owner = parent;
        onStartRender = std::move(startCb);
        onCancelRender = std::move(cancelCb);

        static bool registered = false;
        if (!registered) {
            WNDCLASSW wc{};
            wc.hbrBackground = CreateSolidBrush(RGB(24, 27, 34));
            wc.lpfnWndProc = wndProc;
            wc.hInstance = app;
            wc.lpszClassName = L"ReaPencilLiveRender";
            wc.hCursor = LoadCursor(nullptr, IDC_ARROW);
            RegisterClassW(&wc);
            registered = true;
        }

        editBrush = CreateSolidBrush(RGB(37, 42, 52));
        editDisBrush = CreateSolidBrush(RGB(34, 38, 46));
        editFont = CreateFontW(-14, 0, 0, 0, FW_SEMIBOLD, 0, 0, 0, DEFAULT_CHARSET, 0, 0, CLEARTYPE_QUALITY, 0, L"Segoe UI");

        DWORD style = WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU;
        DWORD exStyle = WS_EX_TOOLWINDOW;
        RECT rc{ 0, 0, kWidth, kHeight };
        AdjustWindowRectEx(&rc, style, FALSE, exStyle);
        hwnd = CreateWindowExW(
            exStyle, L"ReaPencilLiveRender", L"ReaPencil Live Render",
            style, CW_USEDEFAULT, CW_USEDEFAULT, rc.right - rc.left, rc.bottom - rc.top,
            parent, nullptr, app, this);
        if (!hwnd) return;

        enableDarkTitleBar(hwnd);
        if (HICON smallIcon = static_cast<HICON>(LoadImageW(app, MAKEINTRESOURCEW(1), IMAGE_ICON, 16, 16, LR_DEFAULTCOLOR))) {
            SendMessageW(hwnd, WM_SETICON, ICON_SMALL, reinterpret_cast<LPARAM>(smallIcon));
        }

        auto makeEdit = [&](int id, int x, int y, int w, int h, DWORD extra) -> HWND {
            HWND e = CreateWindowExW(0, L"EDIT", L"", WS_CHILD | WS_VISIBLE | ES_AUTOHSCROLL | extra,
                                     x, y, w, h, hwnd, reinterpret_cast<HMENU>(INT_PTR(id)), app, nullptr);
            SendMessageW(e, WM_SETFONT, reinterpret_cast<WPARAM>(editFont), TRUE);
            return e;
        };

        // Resolution W x H and Frame Range Start .. End on y = 372
        editW     = makeEdit(kIdEditW,     38,  373, 72, 22, ES_CENTER | ES_NUMBER);
        editH     = makeEdit(kIdEditH,     132, 373, 72, 22, ES_CENTER | ES_NUMBER);
        editStart = makeEdit(kIdEditStart, 326, 373, 74, 22, ES_CENTER);
        editEnd   = makeEdit(kIdEditEnd,   424, 373, 74, 22, ES_CENTER);
        // Output path on y = 457
        editPath  = makeEdit(kIdEditPath,  20,  457, 386, 22, ES_LEFT);

        syncControlsFromConfig();
    }

    void destroy() {
        if (hwnd) {
            DestroyWindow(hwnd);
            hwnd = nullptr;
        }
        if (editFont) { DeleteObject(editFont); editFont = nullptr; }
        if (editBrush) { DeleteObject(editBrush); editBrush = nullptr; }
        if (editDisBrush) { DeleteObject(editDisBrush); editDisBrush = nullptr; }
    }

    void syncControlsFromConfig() {
        if (!hwnd) return;
        suppressEditNotify = true;
        SetWindowTextW(editW, std::to_wstring(config.width).c_str());
        SetWindowTextW(editH, std::to_wstring(config.height).c_str());
        SetWindowTextW(editStart, std::to_wstring(config.startFrame).c_str());
        SetWindowTextW(editEnd, std::to_wstring(config.endFrame).c_str());
        SetWindowTextW(editPath, config.outputPath.c_str());
        EnableWindow(editW, !progress.active);
        EnableWindow(editH, !progress.active);
        EnableWindow(editStart, !progress.active && config.outputMode == 1u);
        EnableWindow(editEnd, !progress.active && config.outputMode == 1u);
        EnableWindow(editPath, !progress.active);
        suppressEditNotify = false;
    }

    void readControlsIntoConfig() {
        if (!hwnd) return;
        auto readInt = [](HWND e, int fallback) -> int {
            wchar_t buf[64] = {};
            GetWindowTextW(e, buf, 64);
            try { return std::stoi(buf); } catch (...) { return fallback; }
        };
        int w = std::clamp(readInt(editW, int(config.width)), 16, 8192);
        int h = std::clamp(readInt(editH, int(config.height)), 16, 8192);
        config.width = uint32_t(w);
        config.height = uint32_t(h);
        int s = readInt(editStart, config.startFrame);
        int e = readInt(editEnd, config.endFrame);
        clampRangeToCache(s, e);
        config.startFrame = s;
        config.endFrame = e;
        wchar_t pbuf[32768] = {};
        GetWindowTextW(editPath, pbuf, 32768);
        if (pbuf[0]) config.outputPath = pbuf;
        config.outputPath = replaceOutputExtension(config.outputPath, config.format);
        syncControlsFromConfig();
    }

    void positionNearOwner() {
        if (!hwnd || !owner) return;
        RECT own{}, win{}, work{};
        GetWindowRect(owner, &own);
        GetWindowRect(hwnd, &win);
        int ww = win.right - win.left;
        int wh = win.bottom - win.top;
        HMONITOR mon = MonitorFromWindow(owner, MONITOR_DEFAULTTONEAREST);
        MONITORINFO mi{ sizeof(mi) };
        if (GetMonitorInfoW(mon, &mi)) work = mi.rcWork;
        else { work = { 0, 0, GetSystemMetrics(SM_CXSCREEN), GetSystemMetrics(SM_CYSCREEN) }; }
        int x = own.left + ((own.right - own.left) - ww) / 2;
        int y = own.top + ((own.bottom - own.top) - wh) / 2;
        x = std::clamp(x, int(work.left + 8), (std::max)(int(work.left + 8), int(work.right - ww - 8)));
        y = std::clamp(y, int(work.top + 8), (std::max)(int(work.top + 8), int(work.bottom - wh - 8)));
        SetWindowPos(hwnd, HWND_TOP, x, y, 0, 0, SWP_NOSIZE | SWP_NOACTIVATE);
    }

    void toggle() {
        if (!hwnd) return;
        if (IsWindowVisible(hwnd)) {
            if (!progress.active) {
                ShowWindow(hwnd, SW_HIDE);
                if (owner) SetFocus(owner);
            }
        } else {
            positionNearOwner();
            syncControlsFromConfig();
            if (!progress.active) resetReadyMessage();
            ShowWindow(hwnd, SW_SHOW);
            SetForegroundWindow(hwnd);
            refresh();
        }
    }

    void refresh() {
        if (hwnd && IsWindowVisible(hwnd)) {
            InvalidateRect(hwnd, nullptr, FALSE);
        }
    }

    void browseOutputPath() {
        if (progress.active) return;
        readControlsIntoConfig();
        wchar_t fileBuf[32768] = {};
        std::wcsncpy(fileBuf, config.outputPath.c_str(), 32767);
        OPENFILENAMEW ofn{};
        ofn.lStructSize = sizeof(ofn);
        ofn.hwndOwner = hwnd;
        ofn.lpstrFile = fileBuf;
        ofn.nMaxFile = 32768;
        if (config.format == 1u) {
            ofn.lpstrFilter = L"OpenEXR Linear HDR (*.exr)\0*.exr\0All Files (*.*)\0*.*\0";
            ofn.lpstrDefExt = L"exr";
        } else if (config.format == 2u) {
            ofn.lpstrFilter = L"MP4 H.264 Video (*.mp4)\0*.mp4\0All Files (*.*)\0*.*\0";
            ofn.lpstrDefExt = L"mp4";
        } else {
            ofn.lpstrFilter = L"PNG Image (*.png)\0*.png\0All Files (*.*)\0*.*\0";
            ofn.lpstrDefExt = L"png";
        }
        ofn.Flags = OFN_OVERWRITEPROMPT | OFN_PATHMUSTEXIST | OFN_NOCHANGEDIR;
        if (GetSaveFileNameW(&ofn)) {
            config.outputPath = replaceOutputExtension(fileBuf, config.format);
            userEditedPath = true;
            syncControlsFromConfig();
            refresh();
        }
    }

    void openOutputFolder() {
        readControlsIntoConfig();
        std::filesystem::path p = progress.lastWrittenFile.empty() ? std::filesystem::path(config.outputPath) : progress.lastWrittenFile;
        std::error_code ec;
        if (std::filesystem::exists(p, ec)) {
            std::wstring arg = L"/select,\"" + p.wstring() + L"\"";
            ShellExecuteW(hwnd, L"open", L"explorer.exe", arg.c_str(), nullptr, SW_SHOWNORMAL);
            return;
        }
        auto dir = p.parent_path();
        if (!dir.empty()) {
            std::filesystem::create_directories(dir, ec);
            ShellExecuteW(hwnd, L"open", dir.c_str(), nullptr, nullptr, SW_SHOWNORMAL);
        }
    }

    void buildLayout() {
        pills.clear();
        const int pad = 16;
        const int innerW = kWidth - pad * 2;
        const int pillH = 28;
        const bool idle = !progress.active;

        auto addRow = [&](int xStart, int widthAvail, int y, int h, int rowGap,
                          const std::vector<std::tuple<std::wstring, ActionKind, uint32_t, bool, bool>>& items) {
            int n = int(items.size());
            int totalGap = rowGap * (std::max)(0, n - 1);
            int w = (widthAvail - totalGap) / (std::max)(1, n);
            int x = xStart;
            for (int i = 0; i < n; ++i) {
                int right = (i == n - 1) ? (xStart + widthAvail) : (x + w);
                const auto& [lbl, kind, val, sel, en] = items[i];
                pills.push_back({ RECT{ x, y, right, y + h }, lbl, kind, val, sel, en && idle, false, false });
                x = right + rowGap;
            }
        };

        // 1. Quality Preset
        addRow(pad, innerW, 34, pillH, 8, {
            { L"Preview (8)",  ActionKind::Preset, 0u, config.preset == 0u, true },
            { L"High (32)",    ActionKind::Preset, 1u, config.preset == 1u, true },
            { L"Final (128)",  ActionKind::Preset, 2u, config.preset == 2u, true },
            { L"Ultra (256)",  ActionKind::Preset, 3u, config.preset == 3u, true },
        });

        // 2. Samples (SPP)
        addRow(pad, innerW, 92, pillH, 6, {
            { L"4",   ActionKind::Spp, 4u,   config.spp == 4u,   true },
            { L"16",  ActionKind::Spp, 16u,  config.spp == 16u,  true },
            { L"32",  ActionKind::Spp, 32u,  config.spp == 32u,  true },
            { L"64",  ActionKind::Spp, 64u,  config.spp == 64u,  true },
            { L"128", ActionKind::Spp, 128u, config.spp == 128u, true },
            { L"256", ActionKind::Spp, 256u, config.spp == 256u, true },
            { L"512", ActionKind::Spp, 512u, config.spp == 512u, true },
        });

        // 3. Scale (left) & Firefly Clamp (right)
        const int halfGap = 14;
        const int leftW = 228;
        const int rightX = pad + leftW + halfGap;
        const int rightW = innerW - leftW - halfGap;
        addRow(pad, leftW, 150, pillH, 6, {
            { L"100% Native", ActionKind::Scale, 100u, config.scalePct == 100u, true },
            { L"150% SSAA",   ActionKind::Scale, 150u, config.scalePct == 150u, true },
        });
        addRow(rightX, rightW, 150, pillH, 6, {
            { L"Off", ActionKind::Clamp, 0u,  config.fireflyClamp <= 0.0f, true },
            { L"12",  ActionKind::Clamp, 12u, std::fabs(config.fireflyClamp - 12.0f) < 0.5f, true },
            { L"8",   ActionKind::Clamp, 8u,  std::fabs(config.fireflyClamp - 8.0f) < 0.5f, true },
            { L"4",   ActionKind::Clamp, 4u,  std::fabs(config.fireflyClamp - 4.0f) < 0.5f, true },
        });

        // 4. Denoiser
        const bool rrAvail = (!rtInfo || rtInfo->dlssRrAvailable);
        addRow(pad, innerW, 208, pillH, 8, {
            { L"OIDN High",   ActionKind::Denoise, 2u, config.denoiseMode == 2u, true },
            { rrAvail ? L"DLSS-RR" : L"DLSS-RR (N/A)", ActionKind::Denoise, 3u, config.denoiseMode == 3u && rrAvail, rrAvail },
            { L"GPU A-Trous", ActionKind::Denoise, 1u, config.denoiseMode == 1u, true },
            { L"Off (Raw)",   ActionKind::Denoise, 0u, config.denoiseMode == 0u, true },
        });

        // 5. Output Mode (left) & Format (right)
        addRow(pad, leftW, 268, pillH, 6, {
            { L"Current Frame", ActionKind::OutputMode, 0u, config.outputMode == 0u, true },
            { L"Frame Range",   ActionKind::OutputMode, 1u, config.outputMode == 1u, true },
        });
        if (config.outputMode == 0u) {
            addRow(rightX, rightW, 268, pillH, 6, {
                { L"PNG (sRGB)", ActionKind::Format, 0u, config.format == 0u, true },
                { L"EXR (HDR)",  ActionKind::Format, 1u, config.format == 1u, true },
            });
        } else {
            addRow(rightX, rightW, 268, pillH, 6, {
                { L"MP4",     ActionKind::Format, 2u, config.format == 2u, true },
                { L"PNG Seq", ActionKind::Format, 0u, config.format == 0u, true },
                { L"EXR Seq", ActionKind::Format, 1u, config.format == 1u, true },
            });
        }

        // 6. Resolution Presets
        std::wstring mayaResLbl = L"Maya (" + std::to_wstring(mayaDefaults.width) + L"x" + std::to_wstring(mayaDefaults.height) + L")";
        std::wstring viewResLbl = L"Viewer (" + std::to_wstring(viewerW) + L"x" + std::to_wstring(viewerH) + L")";
        addRow(pad, innerW, 328, pillH, 8, {
            { mayaResLbl, ActionKind::ResMode, 0u, config.resMode == 0u, true },
            { viewResLbl, ActionKind::ResMode, 1u, config.resMode == 1u, true },
            { L"Custom",  ActionKind::ResMode, 2u, config.resMode == 2u, true },
        });

        // 7. Browse button right of output path edit
        pills.push_back({
            RECT{ kWidth - pad - 92, 454, kWidth - pad, 482 },
            L"Browse...", ActionKind::Browse, 0u, false, idle, false, false
        });

        // 8. Footer Open Folder & Start/Cancel Render
        pills.push_back({
            RECT{ pad, kHeight - 48, pad + 130, kHeight - 14 },
            L"Open Folder", ActionKind::OpenFolder, 0u, false, true, false, false
        });
        pills.push_back({
            RECT{ kWidth - pad - 180, kHeight - 48, kWidth - pad, kHeight - 14 },
            progress.active ? L"Cancel  (Esc)" : L"Start Render",
            ActionKind::StartOrCancel, 0u, false, true, !progress.active, progress.active
        });
    }

    void paint(HDC dc) {
        buildLayout();
        RECT rc{};
        GetClientRect(hwnd, &rc);
        int w = rc.right, h = rc.bottom;
        if (w < 1 || h < 1) return;

        HDC mem = CreateCompatibleDC(dc);
        HBITMAP bmp = CreateCompatibleBitmap(dc, w, h);
        HGDIOBJ oldBmp = SelectObject(mem, bmp);
        SetBkMode(mem, TRANSPARENT);

        auto fillRect = [&](int l, int t, int r, int b, COLORREF col) {
            RECT x{ l, t, r, b };
            HBRUSH br = CreateSolidBrush(col);
            FillRect(mem, &x, br);
            DeleteObject(br);
        };
        auto frameRect = [&](const RECT& r, COLORREF col) {
            HBRUSH br = CreateSolidBrush(col);
            FrameRect(mem, &r, br);
            DeleteObject(br);
        };

        const COLORREF bg = RGB(24, 27, 34);
        const COLORREF card = RGB(33, 37, 46);
        const COLORREF editBox = RGB(37, 42, 52);
        const COLORREF pillBg = RGB(45, 51, 62);
        const COLORREF pillHover = RGB(58, 66, 80);
        const COLORREF pillSel = RGB(24, 91, 77);
        const COLORREF pillPrimary = RGB(24, 114, 94);
        const COLORREF pillPrimaryHover = RGB(32, 138, 114);
        const COLORREF pillDanger = RGB(140, 48, 52);
        const COLORREF pillDangerHover = RGB(168, 58, 62);
        const COLORREF pillDis = RGB(34, 38, 46);
        const COLORREF borderSel = RGB(77, 226, 181);
        const COLORREF borderDim = RGB(58, 65, 78);
        const COLORREF white = RGB(239, 243, 248);
        const COLORREF gray = RGB(157, 168, 182);
        const COLORREF dimText = RGB(96, 106, 120);
        const COLORREF mint = RGB(77, 226, 181);
        const COLORREF warn = RGB(255, 160, 90);

        fillRect(0, 0, w, h, bg);

        HFONT labelFont = CreateFontW(-12, 0, 0, 0, FW_SEMIBOLD, 0, 0, 0, DEFAULT_CHARSET, 0, 0, CLEARTYPE_QUALITY, 0, L"Segoe UI");
        HFONT pillFont  = CreateFontW(-14, 0, 0, 0, FW_SEMIBOLD, 0, 0, 0, DEFAULT_CHARSET, 0, 0, CLEARTYPE_QUALITY, 0, L"Segoe UI");
        HFONT infoFont  = CreateFontW(-12, 0, 0, 0, FW_NORMAL,   0, 0, 0, DEFAULT_CHARSET, 0, 0, CLEARTYPE_QUALITY, 0, L"Segoe UI");

        auto drawText = [&](HFONT f, const std::wstring& s, int l, int t, int r, int b, COLORREF col, UINT align = DT_LEFT) {
            SelectObject(mem, f);
            SetTextColor(mem, col);
            RECT tr{ l, t, r, b };
            DrawTextW(mem, s.c_str(), -1, &tr, DT_SINGLELINE | DT_VCENTER | DT_END_ELLIPSIS | DT_NOPREFIX | align);
        };

        const int pad = 16;
        const int rightX = pad + 228 + 14;
        drawText(labelFont, L"QUALITY PRESET", pad, 14, w - pad, 30, gray);
        drawText(labelFont, L"SAMPLES PER FRAME (SPP)", pad, 72, w - pad, 88, gray);
        drawText(labelFont, L"INTERNAL SCALE", pad, 130, rightX - 10, 146, gray);
        drawText(labelFont, L"FIREFLY CLAMP", rightX, 130, w - pad, 146, gray);
        drawText(labelFont, L"FINAL DENOISER", pad, 188, w - pad, 204, gray);
        drawText(labelFont, L"OUTPUT MODE", pad, 248, rightX - 10, 264, gray);
        drawText(labelFont, L"FORMAT", rightX, 248, w - pad, 264, gray);
        drawText(labelFont, L"RESOLUTION  (MAYA RENDER SETTINGS DEFAULT)", pad, 308, w - pad, 324, gray);

        // Dark edit box frames & labels for W x H and Start .. End
        drawText(labelFont, L"W", 16, 372, 34, 396, gray, DT_CENTER);
        drawText(labelFont, L"x", 112, 372, 130, 396, gray, DT_CENTER);
        drawText(labelFont, L"H", 208, 372, 226, 396, gray, DT_LEFT);
        drawText(labelFont, L"FRAMES", 258, 372, 320, 396, config.outputMode == 1u ? gray : dimText, DT_RIGHT);
        drawText(labelFont, L"..", 402, 372, 422, 396, config.outputMode == 1u ? gray : dimText, DT_CENTER);

        auto drawEditFrame = [&](int l, int t, int r, int b, bool en) {
            fillRect(l, t, r, b, en ? editBox : pillDis);
            RECT fr{ l, t, r, b };
            frameRect(fr, borderDim);
        };
        drawEditFrame(34,  370, 114, 398, !progress.active);
        drawEditFrame(128, 370, 208, 398, !progress.active);
        drawEditFrame(322, 370, 404, 398, !progress.active && config.outputMode == 1u);
        drawEditFrame(420, 370, 502, 398, !progress.active && config.outputMode == 1u);

        uint32_t intW = 0, intH = 0;
        resolveRenderInternalSize(config.width, config.height, config.scalePct, intW, intH);
        std::wostringstream resNote;
        resNote << L"Internal trace: " << intW << L"x" << intH
                << L"   ·   Cached: " << cachedFirst << L".." << cachedLast
                << L"   ·   " << int(sceneFps + 0.5) << L" fps";
        drawText(infoFont, resNote.str(), pad, 404, w - pad, 422, gray);

        drawText(labelFont, L"OUTPUT PATH", pad, 434, w - pad, 450, gray);
        drawEditFrame(pad, 454, kWidth - pad - 100, 482, !progress.active);

        // Pills
        for (int i = 0; i < int(pills.size()); ++i) {
            const auto& p = pills[i];
            bool hovered = (i == hoverIndex && p.enabled);
            COLORREF fill = pillBg;
            COLORREF txt = white;
            if (!p.enabled) { fill = pillDis; txt = dimText; }
            else if (p.danger) { fill = hovered ? pillDangerHover : pillDanger; txt = white; }
            else if (p.primary) { fill = hovered ? pillPrimaryHover : pillPrimary; txt = white; }
            else if (p.selected) { fill = pillSel; txt = mint; }
            else if (hovered) { fill = pillHover; }

            fillRect(p.rect.left, p.rect.top, p.rect.right, p.rect.bottom, fill);
            if (p.selected || p.primary) frameRect(p.rect, borderSel);
            else if (hovered || p.kind == ActionKind::Browse || p.kind == ActionKind::OpenFolder) frameRect(p.rect, borderDim);
            drawText(pillFont, p.label, p.rect.left + 4, p.rect.top, p.rect.right - 4, p.rect.bottom, txt, DT_CENTER);
        }

        // Progress card (y = 496 .. 576)
        fillRect(pad, 496, kWidth - pad, 576, card);
        RECT cardRect{ pad, 496, kWidth - pad, 576 };
        frameRect(cardRect, progress.failed ? warn : progress.active ? borderSel : borderDim);

        drawText(pillFont, progress.statusLine, pad + 12, 502, kWidth - pad - 12, 524,
                 progress.failed ? warn : (progress.active || progress.completed) ? mint : white);

        const int barL = pad + 12;
        const int barR = kWidth - pad - 56;
        const int barT = 532, barB = 540;
        fillRect(barL, barT, barR, barB, RGB(60, 68, 82));
        double frac = std::clamp(progress.fraction, 0.0, 1.0);
        int fillW = int((barR - barL) * frac + 0.5);
        if (fillW > 0) fillRect(barL, barT, barL + fillW, barB, progress.failed ? warn : mint);
        int pct = int(frac * 100.0 + 0.5);
        drawText(infoFont, std::to_wstring(pct) + L"%", barR + 6, 526, kWidth - pad - 8, 546, white, DT_RIGHT);

        drawText(infoFont, progress.detailLine, pad + 12, 550, kWidth - pad - 12, 570,
                 progress.failed ? warn : gray);

        BitBlt(dc, 0, 0, w, h, mem, 0, 0, SRCCOPY);
        SelectObject(mem, oldBmp);
        DeleteObject(labelFont);
        DeleteObject(pillFont);
        DeleteObject(infoFont);
        DeleteObject(bmp);
        DeleteDC(mem);
    }

    int hitTest(int x, int y) const {
        POINT pt{ x, y };
        for (int i = 0; i < int(pills.size()); ++i) {
            if (PtInRect(&pills[i].rect, pt)) return i;
        }
        return -1;
    }

    void clickAt(int x, int y) {
        buildLayout();
        int idx = hitTest(x, y);
        if (idx < 0 || !pills[idx].enabled) return;
        const auto& p = pills[idx];

        switch (p.kind) {
            case ActionKind::Preset:
                applyRenderPreset(config, p.value, !rtInfo || rtInfo->dlssRrAvailable);
                progress.completed = progress.failed = false;
                progress.fraction = 0.0;
                resetReadyMessage();
                break;
            case ActionKind::Spp:
                config.spp = p.value;
                progress.completed = progress.failed = false;
                resetReadyMessage();
                break;
            case ActionKind::Scale:
                config.scalePct = p.value;
                progress.completed = progress.failed = false;
                resetReadyMessage();
                break;
            case ActionKind::Clamp:
                config.fireflyClamp = float(p.value);
                progress.completed = progress.failed = false;
                resetReadyMessage();
                break;
            case ActionKind::Denoise:
                config.denoiseMode = p.value;
                progress.completed = progress.failed = false;
                resetReadyMessage();
                break;
            case ActionKind::OutputMode:
                config.outputMode = p.value;
                if (config.outputMode == 0u && config.format == 2u) {
                    config.format = 0u; // MP4 not valid for single frame -> switch to PNG
                }
                config.outputPath = replaceOutputExtension(config.outputPath, config.format);
                progress.completed = progress.failed = false;
                syncControlsFromConfig();
                resetReadyMessage();
                break;
            case ActionKind::Format:
                config.format = p.value;
                config.outputPath = replaceOutputExtension(config.outputPath, config.format);
                progress.completed = progress.failed = false;
                syncControlsFromConfig();
                resetReadyMessage();
                break;
            case ActionKind::ResMode:
                config.resMode = p.value;
                if (p.value == 0u) {
                    config.width = mayaDefaults.width;
                    config.height = mayaDefaults.height;
                    userEditedRes = false;
                } else if (p.value == 1u) {
                    config.width = viewerW;
                    config.height = viewerH;
                    userEditedRes = true;
                } else {
                    userEditedRes = true;
                }
                syncControlsFromConfig();
                resetReadyMessage();
                break;
            case ActionKind::Browse:
                browseOutputPath();
                return;
            case ActionKind::OpenFolder:
                openOutputFolder();
                return;
            case ActionKind::StartOrCancel:
                if (progress.active) {
                    progress.cancelRequested = true;
                    progress.statusLine = L"Cancelling...";
                    if (onCancelRender) onCancelRender();
                } else {
                    readControlsIntoConfig();
                    progress.statusLine = L"Starting render...";
                    progress.fraction = 0.0;
                    if (onStartRender) onStartRender();
                }
                break;
        }
        refresh();
    }

    static LRESULT CALLBACK wndProc(HWND h, UINT msg, WPARAM wp, LPARAM lp) {
        RenderWindow* self = nullptr;
        if (msg == WM_NCCREATE) {
            auto cs = reinterpret_cast<CREATESTRUCTW*>(lp);
            self = reinterpret_cast<RenderWindow*>(cs->lpCreateParams);
            SetWindowLongPtrW(h, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(self));
        } else {
            self = reinterpret_cast<RenderWindow*>(GetWindowLongPtrW(h, GWLP_USERDATA));
        }
        if (!self) return DefWindowProcW(h, msg, wp, lp);

        if (msg == WM_CTLCOLOREDIT) {
            HDC edc = reinterpret_cast<HDC>(wp);
            SetTextColor(edc, RGB(239, 243, 248));
            SetBkColor(edc, RGB(37, 42, 52));
            return reinterpret_cast<LRESULT>(self->editBrush);
        }
        if (msg == WM_CTLCOLORSTATIC) {
            HDC edc = reinterpret_cast<HDC>(wp);
            SetTextColor(edc, RGB(96, 106, 120));
            SetBkColor(edc, RGB(34, 38, 46));
            return reinterpret_cast<LRESULT>(self->editDisBrush);
        }
        if (msg == WM_COMMAND && HIWORD(wp) == EN_CHANGE && !self->suppressEditNotify) {
            int id = LOWORD(wp);
            if (id == kIdEditW || id == kIdEditH) {
                self->userEditedRes = true;
                self->config.resMode = 2u;
                wchar_t wb[32] = {}, hb[32] = {};
                GetWindowTextW(self->editW, wb, 32);
                GetWindowTextW(self->editH, hb, 32);
                try {
                    int wv = std::stoi(wb), hv = std::stoi(hb);
                    if (wv >= 16 && wv <= 8192) self->config.width = uint32_t(wv);
                    if (hv >= 16 && hv <= 8192) self->config.height = uint32_t(hv);
                } catch (...) {}
                self->resetReadyMessage();
                self->refresh();
            } else if (id == kIdEditStart || id == kIdEditEnd) {
                self->userEditedRange = true;
            } else if (id == kIdEditPath) {
                self->userEditedPath = true;
            }
            return 0;
        }
        if (msg == WM_CLOSE) {
            if (self->progress.active) {
                self->progress.cancelRequested = true;
                self->progress.statusLine = L"Cancelling...";
                if (self->onCancelRender) self->onCancelRender();
                self->refresh();
                return 0;
            }
            ShowWindow(h, SW_HIDE);
            if (self->owner) {
                InvalidateRect(self->owner, nullptr, FALSE);
                SetFocus(self->owner);
            }
            return 0;
        }
        if (msg == WM_KEYDOWN && wp == VK_ESCAPE) {
            if (self->progress.active) {
                self->progress.cancelRequested = true;
                self->progress.statusLine = L"Cancelling...";
                if (self->onCancelRender) self->onCancelRender();
                self->refresh();
            } else {
                ShowWindow(h, SW_HIDE);
                if (self->owner) {
                    InvalidateRect(self->owner, nullptr, FALSE);
                    SetFocus(self->owner);
                }
            }
            return 0;
        }
        if (msg == WM_PAINT) {
            PAINTSTRUCT ps{};
            HDC dc = BeginPaint(h, &ps);
            self->paint(dc);
            EndPaint(h, &ps);
            return 0;
        }
        if (msg == WM_MOUSEMOVE) {
            if (!self->trackingMouse) {
                TRACKMOUSEEVENT tme{ sizeof(tme), TME_LEAVE, h, 0 };
                TrackMouseEvent(&tme);
                self->trackingMouse = true;
            }
            int idx = self->hitTest(short(LOWORD(lp)), short(HIWORD(lp)));
            if (idx != self->hoverIndex) {
                self->hoverIndex = idx;
                InvalidateRect(h, nullptr, FALSE);
            }
            return 0;
        }
        if (msg == WM_MOUSELEAVE) {
            self->trackingMouse = false;
            if (self->hoverIndex != -1) {
                self->hoverIndex = -1;
                InvalidateRect(h, nullptr, FALSE);
            }
            return 0;
        }
        if (msg == WM_LBUTTONDOWN) {
            self->clickAt(short(LOWORD(lp)), short(HIWORD(lp)));
            return 0;
        }
        return DefWindowProcW(h, msg, wp, lp);
    }
};

} // namespace live
