#pragma once
// Shader drivers can block both the renderer and Maya's event loop for minutes.
// Only the status window lives on this thread. No DCC or device calls here.
#include <windows.h>
#include <atomic>
#include <thread>
#include <cwchar>
#include <algorithm>
#pragma comment(lib, "gdi32.lib")

namespace reatoon_rtx {
class ShaderProgress {
public:
    enum class Task { Preview, Live, Wavefront, Viewport };
    enum class Language { Off, Korean, English };
    static void configure(Language language) { preference.store(language); }

    explicit ShaderProgress(Task task, bool enabled=true) noexcept
        : task_(task), language_(preference.load()) {
        if (!enabled || language_==Language::Off) return;
        stop_=CreateEventW(nullptr,TRUE,FALSE,nullptr);
        if (!stop_) return;
        started_=GetTickCount64();
        try { thread_=std::thread([this]{ run(); }); }
        catch (...) { CloseHandle(stop_); stop_=nullptr; }
    }
    ~ShaderProgress() { close(); }
    ShaderProgress(const ShaderProgress&)=delete;
    ShaderProgress& operator=(const ShaderProgress&)=delete;

    // Zero-based index of the current operation. Never estimate compiler
    // progress from elapsed time: one driver call can dominate the whole job.
    void step(unsigned index) noexcept { index_.store(index,std::memory_order_relaxed); }
    void close() noexcept {
        if (!stop_) return;
        SetEvent(stop_);
        thread_.join();
        CloseHandle(stop_);
        stop_=nullptr;
    }

private:
    struct Label { const wchar_t* ko; const wchar_t* en; };
    static constexpr Label startup[]={
        {L"그래픽 장치 연결",L"Connecting to the GPU"},
        {L"셰이더 파일 읽기",L"Reading shader files"},
        {L"경로 추적 셰이더 컴파일",L"Compiling the path tracer"},
        {L"노이즈 제거 셰이더 컴파일",L"Compiling the denoiser"},
        {L"GPU 버퍼 준비",L"Preparing GPU buffers"},
        {L"업스케일링 준비",L"Preparing upscaling"},
        {L"프레임 생성 기능 확인",L"Checking frame generation"},
        {L"라인 셰이더 준비",L"Preparing line shaders"},
        {L"화면 합성 셰이더 컴파일",L"Compiling the compositor"},
        {L"출력 셰이더 컴파일",L"Compiling the output shader"}
    };
    static constexpr Label vp[]={
        {L"그림자 셰이더 컴파일",L"Compiling the shadow shader"},
        {L"재질 텍스처 준비",L"Preparing material textures"},
        {L"툰 셰이더 컴파일",L"Compiling the toon shader"}
    };
    inline static std::atomic<Language> preference{Language::Off};
    inline static std::atomic_flag visible=ATOMIC_FLAG_INIT;
    static constexpr wchar_t className[]=L"ReaPencil.ShaderProgress";
    static constexpr int width=432, height=194;
    Task task_;
    Language language_;
    std::atomic<unsigned> index_{0};
    HANDLE stop_=nullptr;
    std::thread thread_;
    ULONGLONG started_=0;
    UINT dpi_=96;

    int px(int value) const { return MulDiv(value,dpi_,96); }
    RECT box(int x,int y,int w,int h) const { return {px(x),px(y),px(x+w),px(y+h)}; }
    bool overHide(POINT pt) const {
        const RECT r=box(344,7,76,34);
        return PtInRect(&r,pt)!=FALSE;
    }
    void paint(HDC target) const {
        const int w=px(width),h=px(height);
        HDC dc=CreateCompatibleDC(target);
        HBITMAP pixels=CreateCompatibleBitmap(target,w,h);
        if (!dc || !pixels) {
            if (dc) DeleteDC(dc);
            if (pixels) DeleteObject(pixels);
            return;
        }
        HGDIOBJ previous=SelectObject(dc,pixels);
        SetBkMode(dc,TRANSPARENT);
        auto fill=[&](RECT r,COLORREF color) {
            SetDCBrushColor(dc,color);
            FillRect(dc,&r,static_cast<HBRUSH>(GetStockObject(DC_BRUSH)));
        };
        const bool ko=language_==Language::Korean;
        auto text=[&](const wchar_t* value,RECT rect,int size,int weight,COLORREF color,UINT align=DT_LEFT) {
            HFONT font=CreateFontW(-px(size),0,0,0,weight,FALSE,FALSE,FALSE,DEFAULT_CHARSET,
                OUT_DEFAULT_PRECIS,CLIP_DEFAULT_PRECIS,CLEARTYPE_QUALITY,DEFAULT_PITCH,
                ko ? L"Malgun Gothic" : L"Segoe UI");
            HGDIOBJ old=SelectObject(dc,font);
            SetTextColor(dc,color);
            DrawTextW(dc,value,-1,&rect,align|DT_SINGLELINE|DT_VCENTER|DT_NOPREFIX|DT_END_ELLIPSIS);
            SelectObject(dc,old);
            DeleteObject(font);
        };
        const auto accent=RGB(103,222,193), muted=RGB(175,184,197), white=RGB(241,244,249);
        const auto elapsed=GetTickCount64()-started_;
        const unsigned total=task_==Task::Wavefront ? 12u : task_==Task::Viewport ? 3u :
                             task_==Task::Live ? 10u : 7u;
        const auto done=std::min(index_.load(std::memory_order_relaxed),total-1);
        const auto percent=(done*100+total/2)/total;
        const auto channel=task_==Task::Wavefront ? L"Wavefront" : task_==Task::Live ?
                           L"Live Viewer" : task_==Task::Viewport ? L"Viewport" : L"RTX Preview";
        fill(box(0,0,width,height),RGB(76,83,94));
        fill(box(1,1,width-2,height-2),RGB(31,34,41));
        fill(box(22,18,4,13),accent);
        wchar_t buf[120];
        swprintf_s(buf,L"ReaPencil   /   %ls",channel);
        text(buf,box(34,10,298,28),13,600,muted);
        text(ko ? L"숨기기" : L"Hide",box(344,9,66,30),12,400,muted,DT_RIGHT);
        text(ko ? L"셰이더 준비 중" : L"Preparing shaders",box(22,44,286,34),22,700,white);
        swprintf_s(buf,L"%u%%",percent);
        text(buf,box(308,44,102,34),24,700,accent,DT_RIGHT);
        RECT bar=box(22,90,388,6);
        fill(bar,RGB(59,66,77));
        int span=bar.right-bar.left;
        int at=bar.left+int(span*done/total);
        fill({bar.left,bar.top,at,bar.bottom},accent);
        // A moving light in the current segment signals activity only.
        int segment=span/int(total), dash=px(10);
        int x=at+int((segment-dash)*(elapsed%1400)/1400);
        fill({x,bar.top,x+dash,bar.bottom},RGB(66,161,147));
        if(task_==Task::Wavefront) {
            static const wchar_t* names[]={L"Generate",L"Intersect",L"Shade",L"Light",L"Resolve",
                L"Schedule",L"Volume",L"Shadow",L"Scatter",L"Subsurface",L"GroupPaths",L"VolumeUniform"};
            swprintf_s(buf,ko ? L"%ls 셰이더 컴파일" : L"Compiling %ls",names[done]);
        } else {
            const auto& label=task_==Task::Viewport ? vp[done] : startup[done];
            wcscpy_s(buf,ko ? label.ko : label.en);
        }
        text(buf,box(22,104,267,26),14,500,white);
        swprintf_s(buf,ko ? L"%u / %u 완료" : L"%u / %u done",done,total);
        text(buf,box(292,104,118,26),13,400,muted,DT_RIGHT);
        fill(box(22,141,388,1),RGB(54,60,70));
        text(ko ? L"첫 실행에는 몇 분이 걸릴 수 있습니다." : L"First use can take a few minutes.",
            box(22,151,263,27),12,400,muted);
        swprintf_s(buf,ko ? L"경과  %02llu:%02llu" : L"Elapsed  %02llu:%02llu",elapsed/60000,(elapsed/1000)%60);
        text(buf,box(286,151,124,27),12,400,muted,DT_RIGHT);
        BitBlt(target,0,0,w,h,dc,0,0,SRCCOPY);
        SelectObject(dc,previous);
        DeleteObject(pixels);
        DeleteDC(dc);
    }
    static LRESULT CALLBACK proc(HWND window,UINT msg,WPARAM wp,LPARAM lp) {
        auto self=reinterpret_cast<ShaderProgress*>(GetWindowLongPtrW(window,GWLP_USERDATA));
        if(msg==WM_NCCREATE){
            self=static_cast<ShaderProgress*>(reinterpret_cast<CREATESTRUCTW*>(lp)->lpCreateParams);
            SetWindowLongPtrW(window,GWLP_USERDATA,reinterpret_cast<LONG_PTR>(self));
        }
        if(self){
            if(msg==WM_ERASEBKGND)return 1;
            if(msg==WM_MOUSEACTIVATE)return MA_NOACTIVATE;
            if(msg==WM_PAINT){
                PAINTSTRUCT ps{};
                auto dc=BeginPaint(window,&ps);
                self->paint(dc);
                EndPaint(window,&ps);
                return 0;
            }
            if(msg==WM_PRINTCLIENT){self->paint(reinterpret_cast<HDC>(wp));return 0;}
            if(msg==WM_SETCURSOR){
                POINT p{};GetCursorPos(&p);ScreenToClient(window,&p);
                SetCursor(LoadCursorW(nullptr,MAKEINTRESOURCEW(self->overHide(p)?32649:32512)));
                return TRUE;
            }
            if(msg==WM_CLOSE || (msg==WM_LBUTTONUP && self->overHide({short(LOWORD(lp)),short(HIWORD(lp))}))){
                DestroyWindow(window);
                return 0;
            }
        }
        return DefWindowProcW(window,msg,wp,lp);
    }
    void run() noexcept {
        // Avoid a flash on cache hits. Concurrent VP2 and DX12 startup share
        // the screen; the second operation can still surface if it outlasts the first.
        if(WaitForSingleObject(stop_,750)!=WAIT_TIMEOUT)return;
        while(visible.test_and_set()){
            if(WaitForSingleObject(stop_,150)!=WAIT_TIMEOUT)return;
        }
        WNDCLASSW wc{};
        wc.hInstance=GetModuleHandleW(nullptr);
        wc.lpszClassName=className;
        wc.lpfnWndProc=proc;
        if(RegisterClassW(&wc)){
            show(wc.hInstance);
            UnregisterClassW(className,wc.hInstance);
        }
        visible.clear();
    }
    void show(HINSTANCE instance) noexcept {
        // Do not own or subclass any Maya window. Cross-thread owner messages
        // can deadlock when Maya is waiting for shader compilation to finish.
        HWND host=GetForegroundWindow();
        DWORD pid=0;
        GetWindowThreadProcessId(host,&pid);
        if(pid!=GetCurrentProcessId())host=nullptr;
        POINT center{};
        RECT rect{};
        if(host && GetWindowRect(host,&rect))
            center={(rect.left+rect.right)/2,(rect.top+rect.bottom)/2};
        else GetCursorPos(&center);
        MONITORINFO mi{sizeof(mi)};
        if(!GetMonitorInfoW(MonitorFromPoint(center,MONITOR_DEFAULTTONEAREST),&mi))return;
        const auto& work=mi.rcWork;
        if(!host)center={(work.left+work.right)/2,(work.top+work.bottom)/2};
        HWND window=CreateWindowExW(WS_EX_TOOLWINDOW|WS_EX_NOACTIVATE,className,
            L"ReaPencil - Shader preparation",WS_POPUP,center.x,center.y,1,1,
            nullptr,nullptr,instance,this);
        if(!window)return;
        dpi_=GetDpiForWindow(window);
        if(!dpi_)dpi_=96;
        int w=px(width),h=px(height);
        auto x=std::max(work.left,std::min(work.right-w,center.x-w/2));
        auto y=std::max(work.top,std::min(work.bottom-h,center.y-h/2));
        if(WaitForSingleObject(stop_,0)==WAIT_TIMEOUT)
            SetWindowPos(window,HWND_TOP,x,y,w,h,SWP_NOACTIVATE|SWP_SHOWWINDOW);
        while(IsWindow(window) && WaitForSingleObject(stop_,0)==WAIT_TIMEOUT){
            InvalidateRect(window,nullptr,FALSE);
            UpdateWindow(window);
            DWORD result=MsgWaitForMultipleObjects(1,&stop_,FALSE,80,QS_ALLINPUT);
            if(result==WAIT_OBJECT_0||result==WAIT_FAILED)break;
            MSG msg;
            while(PeekMessageW(&msg,nullptr,0,0,PM_REMOVE)){
                TranslateMessage(&msg);DispatchMessageW(&msg);
            }
        }
        if(IsWindow(window))DestroyWindow(window);
    }
};
} // namespace reatoon_rtx
