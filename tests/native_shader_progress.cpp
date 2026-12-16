// Windows interactive smoke test. Build with /std:c++17 /EHsc /utf-8 /I native user32.lib
#define NOMINMAX
#include "shader_progress.h"
#include <cassert>
#include <cstdio>
using Progress=reatoon_rtx::ShaderProgress;

static HWND popup(){
    HWND found=nullptr;
    EnumWindows([](HWND h,LPARAM p)->BOOL{
        DWORD pid;
        GetWindowThreadProcessId(h,&pid);
        if(pid!=GetCurrentProcessId() || !IsWindowVisible(h))return TRUE;
        wchar_t name[80]={};
        GetClassNameW(h,name,80);
        if(wcscmp(name,L"ReaPencil.ShaderProgress"))return TRUE;
        assert(!*reinterpret_cast<HWND*>(p));
        *reinterpret_cast<HWND*>(p)=h;
        return TRUE;
    },reinterpret_cast<LPARAM>(&found));
    return found;
}

static HWND waitForPopup(){
    for(int i=0;i<120;++i){
        if(auto w=popup())return w;
        Sleep(25);
    }
    assert(false);
    return nullptr;
}

int main(){
    using Task=Progress::Task;
    {
        Progress silent(Task::Preview);
        Sleep(800);
        assert(!popup());
    }
    Progress::configure(Progress::Language::Korean);
    {
        Progress quick(Task::Live);
        Sleep(100);
        assert(!popup());
    }
    {
        Progress first(Task::Preview);
        first.step(2);
        HWND h=waitForPopup();
        assert(GetWindowLongPtrW(h,GWL_EXSTYLE)&WS_EX_NOACTIVATE);
        assert(GetForegroundWindow()!=h);
        Progress second(Task::Viewport);
        Sleep(850);
        assert(popup()==h);
        SendMessageW(h,WM_CLOSE,0,0);
        assert(!IsWindow(h));
        first.step(4); // Closing the window must not cancel its caller.
        HWND next=waitForPopup();
        assert(next!=h);
        second.close();
        second.close();
        assert(!popup());
    }
    {
        Progress wave(Task::Wavefront);
        wave.step(4);
        auto window=waitForPopup();
        for(unsigned i=5;i<12;++i){
            wave.step(i);
            Sleep(30);
            assert(popup()==window);
        }
    }
    assert(!popup());
    Progress::configure(Progress::Language::English);
    {
        Progress live(Task::Live);
        live.step(9);
        waitForPopup();
    }
    assert(!popup());
    std::puts("PASS suppressed, fast, concurrent, hidden, non-activating, Wavefront and Live popups");
}
