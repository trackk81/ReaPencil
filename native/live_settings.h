#pragma once
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <algorithm>
#include <array>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <functional>
#include <sstream>
#include <string>
#include <tuple>
#include <vector>

namespace live {

struct RenderSettings {
    uint32_t upscaler = 0;            // 0=NVIDIA DLSS, 1=AMD FSR, 2=Intel XeSS
    uint32_t dlssMode = 2;            // 0=Native 100%, 1=DLAA/NativeAA 100%, 2=Quality 67%, 3=Balanced 58%, 4=Perf 50%, 5=Ultra 33%
    uint32_t denoiseMode = 3;         // 0=Off, 1=GPU A-Trous, 2=Hybrid (GPU + OIDN AI), 3=DLSS Ray Reconstruction
    uint32_t sppThisFrame = 1;        // 1, 2, 4, 8, 16
    uint32_t pausedTargetSamples = 24;// 1, 16, 24, 64, 128, 256, 512
    bool fullPlaybackQuality = true;  // true=Full Rays during playback, false=Fast Rays
    uint32_t frameGenMode = 0;        // 0=Off, 1=Auto, 2=2x, 3=3x, 4=4x, 5=5x, 6=6x (Playback only)

    bool operator==(const RenderSettings& o) const {
        return upscaler == o.upscaler &&
               dlssMode == o.dlssMode &&
               denoiseMode == o.denoiseMode &&
               sppThisFrame == o.sppThisFrame &&
               pausedTargetSamples == o.pausedTargetSamples &&
               fullPlaybackQuality == o.fullPlaybackQuality &&
               frameGenMode == o.frameGenMode;
    }
    bool operator!=(const RenderSettings& o) const { return !(*this == o); }
};

struct RenderRuntimeInfo {
    uint32_t renderW = 0, renderH = 0;
    uint32_t displayW = 0, displayH = 0;
    uint32_t accumSamples = 0;
    uint32_t targetSamples = 24;
    bool paused = false;
    bool dlssAvailable = false;
    bool dlssRrAvailable = false;
    bool dlssFgAvailable = false;
    int dlssFgMaxMult = 1;            // 1=unsupported, 2=RTX 40, 6=RTX 50+
    bool fsrFgAvailable = false;
    uint32_t activeFgMult = 1;
    double displayHz = 60.0;
    bool oidnDetected = false;
    int oidnDeviceType = 0;           // 0=unavail, 1=CPU, 2=SYCL, 3=CUDA, 4=HIP
    bool usedCpuFallback = false;
    std::wstring dlssInfo;
    std::wstring dlssFgInfo;
    std::wstring oidnInfo;
    std::wstring altUpscalerInfo;
};

inline int supportedFgMaxMult(uint32_t upscaler, const RenderRuntimeInfo* info) {
    if (!info) return (upscaler == 0u) ? 6 : (upscaler == 1u ? 2 : 1);
    if (upscaler == 0u) return info->dlssFgAvailable ? std::clamp(info->dlssFgMaxMult, 1, 6) : 1;
    if (upscaler == 1u) return info->fsrFgAvailable ? 2 : 1;
    return 1;
}

inline uint32_t clampFgModeForLimit(uint32_t mode, int maxMult) {
    if (maxMult < 2 || mode == 0u) return 0u;
    if (mode == 1u) return 1u;
    return std::clamp(mode, 2u, uint32_t(std::clamp(maxMult, 2, 6)));
}

inline std::wstring utf8ToWideSettings(const std::string& s) {
    if (s.empty()) return {};
    int len = MultiByteToWideChar(CP_UTF8, 0, s.data(), int(s.size()), nullptr, 0);
    if (len <= 0) return {};
    std::wstring out(len, 0);
    MultiByteToWideChar(CP_UTF8, 0, s.data(), int(s.size()), out.data(), len);
    return out;
}

inline RenderSettings sanitizeRenderSettings(RenderSettings s) {
    s.upscaler = (std::min)(s.upscaler, 2u);
    s.dlssMode = (std::min)(s.dlssMode, 5u);
    s.denoiseMode = (std::min)(s.denoiseMode, 3u);
    static constexpr uint32_t kAllowedSpp[] = { 1, 2, 4, 8, 16 };
    uint32_t bestSpp = 1;
    for (uint32_t v : kAllowedSpp) {
        if (s.sppThisFrame >= v) bestSpp = v;
    }
    s.sppThisFrame = bestSpp;
    static constexpr uint32_t kAllowedPaused[] = { 1, 16, 24, 64, 128, 256, 512 };
    uint32_t bestPaused = 24;
    uint32_t bestDist = UINT32_MAX;
    for (uint32_t v : kAllowedPaused) {
        uint32_t d = (s.pausedTargetSamples > v) ? (s.pausedTargetSamples - v) : (v - s.pausedTargetSamples);
        if (d < bestDist) { bestDist = d; bestPaused = v; }
    }
    s.pausedTargetSamples = bestPaused;
    s.frameGenMode = (std::min)(s.frameGenMode, 6u);
    return s;
}

inline std::filesystem::path renderSettingsFilePath() {
    wchar_t buf[32768] = {};
    DWORD n = GetEnvironmentVariableW(L"LOCALAPPDATA", buf, 32768);
    if (n == 0 || n >= 32768) return {};
    return std::filesystem::path(buf) / L"ReaPencil" / L"live_viewer_settings.cfg";
}

inline RenderSettings loadRenderSettings() {
    RenderSettings s{};
    auto path = renderSettingsFilePath();
    if (path.empty()) return s;
    std::ifstream in(path);
    if (!in) return s;
    std::string key;
    uint32_t val = 0;
    while (in >> key >> val) {
        if (key == "upscaler") s.upscaler = val;
        else if (key == "dlssMode") s.dlssMode = val;
        else if (key == "denoiseMode") s.denoiseMode = val;
        else if (key == "sppThisFrame") s.sppThisFrame = val;
        else if (key == "pausedTargetSamples") s.pausedTargetSamples = val;
        else if (key == "fullPlaybackQuality") s.fullPlaybackQuality = (val != 0);
        else if (key == "frameGenMode") s.frameGenMode = val;
    }
    return sanitizeRenderSettings(s);
}

inline void saveRenderSettings(const RenderSettings& raw) {
    auto path = renderSettingsFilePath();
    if (path.empty()) return;
    std::error_code ec;
    std::filesystem::create_directories(path.parent_path(), ec);
    auto s = sanitizeRenderSettings(raw);
    auto tmp = path;
    tmp += L".tmp";
    std::ofstream out(tmp, std::ios::trunc);
    if (!out) return;
    out << "upscaler " << s.upscaler << "\n"
        << "dlssMode " << s.dlssMode << "\n"
        << "denoiseMode " << s.denoiseMode << "\n"
        << "sppThisFrame " << s.sppThisFrame << "\n"
        << "pausedTargetSamples " << s.pausedTargetSamples << "\n"
        << "fullPlaybackQuality " << (s.fullPlaybackQuality ? 1 : 0) << "\n"
        << "frameGenMode " << s.frameGenMode << "\n";
    out.close();
    if (out) {
        MoveFileExW(tmp.c_str(), path.c_str(), MOVEFILE_REPLACE_EXISTING);
    }
}

inline void enableDarkTitleBar(HWND hwnd) {
    HMODULE dwm = LoadLibraryW(L"dwmapi.dll");
    if (!dwm) return;
    using Fn = HRESULT(WINAPI*)(HWND, DWORD, LPCVOID, DWORD);
    auto fn = reinterpret_cast<Fn>(GetProcAddress(dwm, "DwmSetWindowAttribute"));
    if (fn) {
        BOOL dark = TRUE;
        fn(hwnd, 20u, &dark, sizeof(dark)); // DWMWA_USE_IMMERSIVE_DARK_MODE (Win10 20H1+ / Win11)
        fn(hwnd, 19u, &dark, sizeof(dark)); // Fallback for earlier Win10 builds
    }
    FreeLibrary(dwm);
}

struct SettingsWindow {
    static constexpr int kWidth = 468;
    static constexpr int kHeight = 574;

    enum class ActionKind {
        Upscaler,
        DlssMode,
        DenoiseMode,
        Spp,
        PausedSamples,
        PlaybackRays,
        FrameGen,
        Reset
    };

    struct Pill {
        RECT rect{};
        std::wstring label;
        ActionKind kind = ActionKind::Reset;
        uint32_t value = 0;
        bool selected = false;
        bool enabled = true;
    };

    HWND hwnd = nullptr;
    HWND owner = nullptr;
    RenderSettings* settings = nullptr;
    const RenderRuntimeInfo* info = nullptr;
    std::function<void(bool needsReset)> onChanged;
    std::vector<Pill> pills;
    int hoverIndex = -1;
    bool trackingMouse = false;
    bool persist = true;

    bool isVisible() const { return hwnd && IsWindowVisible(hwnd); }

    void create(HINSTANCE app, HWND parent, RenderSettings* s, const RenderRuntimeInfo* rtInfo,
                bool shouldPersist, std::function<void(bool)> changedCb) {
        owner = parent;
        settings = s;
        info = rtInfo;
        persist = shouldPersist;
        onChanged = std::move(changedCb);

        static bool registered = false;
        if (!registered) {
            WNDCLASSW wc{};
            wc.hbrBackground = CreateSolidBrush(RGB(24, 27, 34));
            wc.lpfnWndProc = wndProc;
            wc.hInstance = app;
            wc.lpszClassName = L"ReaPencilLiveSettings";
            wc.hCursor = LoadCursor(nullptr, IDC_ARROW);
            RegisterClassW(&wc);
            registered = true;
        }

        DWORD style = WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU;
        DWORD exStyle = WS_EX_TOOLWINDOW;
        RECT rc{ 0, 0, kWidth, kHeight };
        AdjustWindowRectEx(&rc, style, FALSE, exStyle);
        hwnd = CreateWindowExW(
            exStyle, L"ReaPencilLiveSettings", L"ReaPencil Live Settings",
            style, CW_USEDEFAULT, CW_USEDEFAULT, rc.right - rc.left, rc.bottom - rc.top,
            parent, nullptr, app, this);
        if (hwnd) {
            enableDarkTitleBar(hwnd);
            if (HICON smallIcon = static_cast<HICON>(LoadImageW(app, MAKEINTRESOURCEW(1), IMAGE_ICON, 16, 16, LR_DEFAULTCOLOR))) {
                SendMessageW(hwnd, WM_SETICON, ICON_SMALL, reinterpret_cast<LPARAM>(smallIcon));
            }
        }
    }

    void destroy() {
        if (hwnd) {
            DestroyWindow(hwnd);
            hwnd = nullptr;
        }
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
        int x = own.right - ww - 20;
        int y = own.bottom - wh - 110;
        if (own.right + ww + 12 <= work.right) {
            x = own.right + 10;
            y = own.top + 40;
        }
        x = std::clamp(x, int(work.left + 8), (std::max)(int(work.left + 8), int(work.right - ww - 8)));
        y = std::clamp(y, int(work.top + 8), (std::max)(int(work.top + 8), int(work.bottom - wh - 8)));
        SetWindowPos(hwnd, HWND_TOP, x, y, 0, 0, SWP_NOSIZE | SWP_NOACTIVATE);
    }

    void toggle() {
        if (!hwnd) return;
        if (IsWindowVisible(hwnd)) {
            ShowWindow(hwnd, SW_HIDE);
            if (owner) SetFocus(owner);
        } else {
            positionNearOwner();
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

    void buildLayout() {
        pills.clear();
        if (!settings) return;
        const int pad = 16;
        const int innerW = kWidth - pad * 2;
        const int gap = 8;
        const int pillH = 28;

        auto addRow = [&](int y, const std::vector<std::tuple<std::wstring, ActionKind, uint32_t, bool, bool>>& items, int rowGap = 8) {
            int n = int(items.size());
            int totalGap = rowGap * (std::max)(0, n - 1);
            int w = (innerW - totalGap) / (std::max)(1, n);
            int x = pad;
            for (int i = 0; i < n; ++i) {
                int right = (i == n - 1) ? (pad + innerW) : (x + w);
                const auto& [lbl, kind, val, sel, en] = items[i];
                pills.push_back({ RECT{ x, y, right, y + pillH }, lbl, kind, val, sel, en });
                x = right + rowGap;
            }
        };

        // 1. Upscaler
        addRow(36, {
            { L"NVIDIA DLSS", ActionKind::Upscaler, 0u, settings->upscaler == 0u, true },
            { L"AMD FSR",     ActionKind::Upscaler, 1u, settings->upscaler == 1u, true },
            { L"Intel XeSS",  ActionKind::Upscaler, 2u, settings->upscaler == 2u, true },
        });

        // 2. Internal Scale / Upscale Quality (dlssMode)
        std::wstring aaLabel = (settings->upscaler == 0u) ? L"DLAA  100%" : L"Native AA  100%";
        addRow(98, {
            { L"Native  100%", ActionKind::DlssMode, 0u, settings->dlssMode == 0u, true },
            { aaLabel,         ActionKind::DlssMode, 1u, settings->dlssMode == 1u, true },
            { L"Quality  67%", ActionKind::DlssMode, 2u, settings->dlssMode == 2u, true },
        });
        addRow(132, {
            { L"Balanced  58%", ActionKind::DlssMode, 3u, settings->dlssMode == 3u, true },
            { L"Perf  50%",     ActionKind::DlssMode, 4u, settings->dlssMode == 4u, true },
            { L"Ultra  33%",    ActionKind::DlssMode, 5u, settings->dlssMode == 5u, true },
        });

        // 3. Denoiser (denoiseMode)
        bool rrAllowed = (settings->upscaler == 0u) && (!info || info->dlssRrAvailable);
        uint32_t effectiveDenoise = (!rrAllowed && settings->denoiseMode == 3u) ? 2u : settings->denoiseMode;
        std::wstring rrLabel = (settings->upscaler != 0u) ? L"DLSS-RR (DLSS only)"
                             : (info && !info->dlssRrAvailable) ? L"DLSS-RR (Unavailable)"
                             : L"DLSS-RR  (AI)";
        addRow(194, {
            { rrLabel,           ActionKind::DenoiseMode, 3u, effectiveDenoise == 3u, rrAllowed },
            { L"Hybrid + OIDN",  ActionKind::DenoiseMode, 2u, effectiveDenoise == 2u, true },
        });
        addRow(228, {
            { L"GPU A-Trous", ActionKind::DenoiseMode, 1u, effectiveDenoise == 1u, true },
            { L"Off  (Raw)",  ActionKind::DenoiseMode, 0u, effectiveDenoise == 0u, true },
        });

        // 4. Samples per Frame (sppThisFrame)
        addRow(290, {
            { L"1",  ActionKind::Spp, 1u,  settings->sppThisFrame == 1u,  true },
            { L"2",  ActionKind::Spp, 2u,  settings->sppThisFrame == 2u,  true },
            { L"4",  ActionKind::Spp, 4u,  settings->sppThisFrame == 4u,  true },
            { L"8",  ActionKind::Spp, 8u,  settings->sppThisFrame == 8u,  true },
            { L"16", ActionKind::Spp, 16u, settings->sppThisFrame == 16u, true },
        });

        // 5. Paused Accumulation Target
        addRow(352, {
            { L"1",   ActionKind::PausedSamples, 1u,   settings->pausedTargetSamples == 1u,   true },
            { L"16",  ActionKind::PausedSamples, 16u,  settings->pausedTargetSamples == 16u,  true },
            { L"24",  ActionKind::PausedSamples, 24u,  settings->pausedTargetSamples == 24u,  true },
            { L"64",  ActionKind::PausedSamples, 64u,  settings->pausedTargetSamples == 64u,  true },
            { L"128", ActionKind::PausedSamples, 128u, settings->pausedTargetSamples == 128u, true },
            { L"256", ActionKind::PausedSamples, 256u, settings->pausedTargetSamples == 256u, true },
            { L"512", ActionKind::PausedSamples, 512u, settings->pausedTargetSamples == 512u, true },
        });

        // 6. Playback Ray Budget
        addRow(414, {
            { L"Full Rays (Quality)", ActionKind::PlaybackRays, 1u, settings->fullPlaybackQuality,  true },
            { L"Fast Rays (Speed)",   ActionKind::PlaybackRays, 0u, !settings->fullPlaybackQuality, true },
        });

        // 7. Frame Generation (Playback)
        const int fgMax = supportedFgMaxMult(settings->upscaler, info);
        const uint32_t effFg = clampFgModeForLimit(settings->frameGenMode, fgMax);
        addRow(476, {
            { L"Off",  ActionKind::FrameGen, 0u, effFg == 0u, true },
            { L"Auto", ActionKind::FrameGen, 1u, effFg == 1u, fgMax >= 2 },
            { L"2x",   ActionKind::FrameGen, 2u, effFg == 2u, fgMax >= 2 },
            { L"3x",   ActionKind::FrameGen, 3u, effFg == 3u, fgMax >= 3 },
            { L"4x",   ActionKind::FrameGen, 4u, effFg == 4u, fgMax >= 4 },
            { L"5x",   ActionKind::FrameGen, 5u, effFg == 5u, fgMax >= 5 },
            { L"6x",   ActionKind::FrameGen, 6u, effFg == 6u, fgMax >= 6 },
        }, 6);

        // Footer Reset button (vertically centered against the status card)
        pills.push_back({
            RECT{ kWidth - pad - 118, kHeight - 44, kWidth - pad, kHeight - 16 },
            L"Reset Defaults", ActionKind::Reset, 0u, false, true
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
        const COLORREF pillBg = RGB(45, 51, 62);
        const COLORREF pillHover = RGB(58, 66, 80);
        const COLORREF pillSel = RGB(24, 91, 77);
        const COLORREF pillDis = RGB(34, 38, 46);
        const COLORREF borderSel = RGB(77, 226, 181);
        const COLORREF borderDim = RGB(58, 65, 78);
        const COLORREF white = RGB(239, 243, 248);
        const COLORREF gray = RGB(157, 168, 182);
        const COLORREF dimText = RGB(96, 106, 120);
        const COLORREF mint = RGB(77, 226, 181);

        fillRect(0, 0, w, h, bg);

        HFONT labelFont = CreateFontW(-13, 0, 0, 0, FW_SEMIBOLD, 0, 0, 0, DEFAULT_CHARSET, 0, 0, CLEARTYPE_QUALITY, 0, L"Segoe UI");
        HFONT pillFont  = CreateFontW(-14, 0, 0, 0, FW_SEMIBOLD, 0, 0, 0, DEFAULT_CHARSET, 0, 0, CLEARTYPE_QUALITY, 0, L"Segoe UI");
        HFONT infoFont  = CreateFontW(-12, 0, 0, 0, FW_NORMAL,   0, 0, 0, DEFAULT_CHARSET, 0, 0, CLEARTYPE_QUALITY, 0, L"Segoe UI");

        auto drawText = [&](HFONT f, const std::wstring& s, int l, int t, int r, int b, COLORREF col, UINT align = DT_LEFT) {
            SelectObject(mem, f);
            SetTextColor(mem, col);
            RECT tr{ l, t, r, b };
            DrawTextW(mem, s.c_str(), -1, &tr, DT_SINGLELINE | DT_VCENTER | DT_END_ELLIPSIS | DT_NOPREFIX | align);
        };

        const int pad = 16;
        drawText(labelFont, L"UPSCALER",                           pad, 14,  w - pad, 32, gray);
        drawText(labelFont, L"INTERNAL RESOLUTION  (dlssMode)",    pad, 76,  w - pad, 94, gray);
        drawText(labelFont, L"DENOISER  (denoiseMode)",            pad, 172, w - pad, 190, gray);
        drawText(labelFont, L"SAMPLES PER FRAME  (sppThisFrame)",  pad, 268, w - pad, 286, gray);
        drawText(labelFont, L"PAUSED ACCUMULATION TARGET  (SPP)",  pad, 330, w - pad, 348, gray);
        drawText(labelFont, L"PLAYBACK RAY QUALITY",               pad, 392, w - pad, 410, gray);
        drawText(labelFont, L"FRAME GENERATION  (PLAYBACK)",       pad, 454, w - pad, 472, gray);

        for (int i = 0; i < int(pills.size()); ++i) {
            const auto& p = pills[i];
            bool hovered = (i == hoverIndex && p.enabled);
            COLORREF fill = !p.enabled ? pillDis : p.selected ? pillSel : hovered ? pillHover : pillBg;
            COLORREF txt  = !p.enabled ? dimText : p.selected ? mint : white;
            fillRect(p.rect.left, p.rect.top, p.rect.right, p.rect.bottom, fill);
            if (p.selected) frameRect(p.rect, borderSel);
            else if (hovered || p.kind == ActionKind::Reset) frameRect(p.rect, borderDim);
            drawText(pillFont, p.label, p.rect.left + 6, p.rect.top, p.rect.right - 6, p.rect.bottom, txt, DT_CENTER);
        }

        // Bottom live status card
        fillRect(pad, kHeight - 50, kWidth - pad - 128, kHeight - 10, card);
        if (info && settings) {
            std::wostringstream line1;
            if (info->renderW && info->displayW) {
                line1 << L"Render " << info->renderW << L"x" << info->renderH
                      << L" -> " << info->displayW << L"x" << info->displayH;
            } else {
                line1 << L"Render initializing...";
            }
            if (info->paused) {
                line1 << L"  |  " << info->accumSamples << L"/" << info->targetSamples << L" SPP";
            } else {
                line1 << L"  |  Live " << settings->sppThisFrame << L" SPP";
                if (info->activeFgMult >= 2u) {
                    line1 << L"  ·  FG " << info->activeFgMult << L"x";
                }
            }
            drawText(infoFont, line1.str(), pad + 8, kHeight - 48, kWidth - pad - 134, kHeight - 30, white);

            std::wstring line2;
            const int fgMax = supportedFgMaxMult(settings->upscaler, info);
            const uint32_t effFg = clampFgModeForLimit(settings->frameGenMode, fgMax);
            if (!info->paused && info->activeFgMult >= 2u) {
                line2 = (settings->upscaler == 1u ? L"FSR Frame Gen " : L"DLSS Frame Gen ")
                      + std::to_wstring(info->activeFgMult) + L"x active ("
                      + std::to_wstring(int(info->displayHz + 0.5)) + L" Hz display)";
            } else if (settings->frameGenMode != 0u && fgMax < 2) {
                if (settings->upscaler == 2u) line2 = L"XeSS does not support Frame Generation";
                else if (settings->upscaler == 1u) line2 = L"AMD FSR Frame Generation unavailable";
                else line2 = info->dlssFgInfo.empty() ? L"DLSS Frame Generation unavailable" : info->dlssFgInfo;
            } else if (info->paused && effFg != 0u) {
                line2 = std::wstring(settings->upscaler == 1u ? L"FSR" : L"DLSS")
                      + L" Frame Gen ready (" + (effFg == 1u ? L"Auto" : std::to_wstring(effFg) + L"x") + L" during playback)";
            } else if (settings->denoiseMode == 3u && settings->dlssMode == 0u && settings->upscaler == 0u && info->dlssRrAvailable) {
                line2 = L"DLSS-RR uses DLAA (100%) on Native scale";
            } else if (settings->denoiseMode == 2u) {
                if (info->oidnDeviceType == 3) line2 = L"OIDN CUDA GPU active (>=16 SPP paused)";
                else if (info->oidnDeviceType > 1) line2 = L"OIDN GPU active (>=16 SPP paused)";
                else if (info->oidnDeviceType == 1) line2 = L"OIDN CPU active (>=16 SPP paused)";
                else if (info->oidnDetected) line2 = L"OIDN detected (activates at >=16 SPP paused)";
                else line2 = L"OIDN DLL not found (using GPU A-Trous)";
            } else if (settings->denoiseMode == 3u && info->dlssRrAvailable && settings->upscaler == 0u) {
                line2 = L"NVIDIA DLSS Ray Reconstruction active";
            } else if (settings->denoiseMode == 1u) {
                line2 = L"GPU Dual-Channel A-Trous active";
            } else if (settings->denoiseMode == 0u) {
                line2 = L"Denoiser off (raw path-traced output)";
            } else if (!info->altUpscalerInfo.empty() && settings->upscaler != 0u) {
                line2 = info->altUpscalerInfo;
            } else {
                line2 = info->dlssInfo.empty() ? L"RTX engine ready" : info->dlssInfo;
            }
            drawText(infoFont, line2, pad + 8, kHeight - 30, kWidth - pad - 134, kHeight - 12,
                     (info->usedCpuFallback || (!info->paused && info->activeFgMult >= 2u)) ? mint : gray);
        }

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
        if (!settings) return;
        buildLayout();
        int idx = hitTest(x, y);
        if (idx < 0 || !pills[idx].enabled) return;
        const auto& p = pills[idx];
        RenderSettings next = *settings;
        bool needsReset = true;

        switch (p.kind) {
            case ActionKind::Upscaler:
                next.upscaler = p.value;
                if (next.upscaler != 0u && next.denoiseMode == 3u) {
                    next.denoiseMode = 2u;
                }
                if (next.upscaler == 2u) {
                    next.frameGenMode = 0u;
                } else if (next.upscaler == 1u && next.frameGenMode > 2u) {
                    next.frameGenMode = 2u;
                }
                break;
            case ActionKind::DlssMode:
                next.dlssMode = p.value;
                break;
            case ActionKind::DenoiseMode:
                next.denoiseMode = p.value;
                break;
            case ActionKind::Spp:
                next.sppThisFrame = p.value;
                break;
            case ActionKind::PausedSamples:
                next.pausedTargetSamples = p.value;
                needsReset = (next.pausedTargetSamples < settings->pausedTargetSamples);
                break;
            case ActionKind::PlaybackRays:
                next.fullPlaybackQuality = (p.value != 0u);
                break;
            case ActionKind::FrameGen:
                next.frameGenMode = p.value;
                break;
            case ActionKind::Reset:
                next = RenderSettings{};
                break;
        }

        next = sanitizeRenderSettings(next);
        if (next != *settings) {
            *settings = next;
            if (persist) saveRenderSettings(*settings);
            if (onChanged) onChanged(needsReset);
        }
        refresh();
    }

    static LRESULT CALLBACK wndProc(HWND h, UINT msg, WPARAM wp, LPARAM lp) {
        SettingsWindow* self = nullptr;
        if (msg == WM_NCCREATE) {
            auto cs = reinterpret_cast<CREATESTRUCTW*>(lp);
            self = reinterpret_cast<SettingsWindow*>(cs->lpCreateParams);
            SetWindowLongPtrW(h, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(self));
        } else {
            self = reinterpret_cast<SettingsWindow*>(GetWindowLongPtrW(h, GWLP_USERDATA));
        }
        if (!self) return DefWindowProcW(h, msg, wp, lp);

        if (msg == WM_CLOSE) {
            ShowWindow(h, SW_HIDE);
            if (self->owner) {
                InvalidateRect(self->owner, nullptr, FALSE);
                SetFocus(self->owner);
            }
            return 0;
        }
        if (msg == WM_KEYDOWN && wp == VK_ESCAPE) {
            ShowWindow(h, SW_HIDE);
            if (self->owner) {
                InvalidateRect(self->owner, nullptr, FALSE);
                SetFocus(self->owner);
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
