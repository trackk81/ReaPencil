#pragma once
// Parent paints the toolbar. The DXGI swap chain owns only the child viewport.
static constexpr int barHeight=92;
static HWND viewport=nullptr;
static double renderAspect=1;
static bool locked=true,videoSeek=false;
static RECT imageArea{};
static int lineCount=0,requiredLineMode=0;
static bool lineWaiting=false;
static bool vectorLines=false,exactLines=false,shading=true,lines=false,autoSync=true,livePose=true,follow=false,seeking=false;
static int selectedCamera=0,progress=100,shown=0;
static std::vector<std::wstring> cameraNames;
static Path sessionDir;
static double displayFps=0;
static std::wstring statusText=L"Loading";
struct CompileOverlayState {
    bool active=false;
    uint32_t done=0,total=0,threads=0,tick=0;
    long long elapsedSec=0;
    std::wstring currentShader;
};
static CompileOverlayState compileOverlay{};
struct BarLayout {
    int bw,shadeW,camW,aspectW,settingsW,renderW;
    int lineX,shadeX,camX,aspectX,settingsX,renderX;
    int rateX,poseX,autoX,followX,syncX;
    explicit BarLayout(int w){
        bw=std::clamp(w/9,86,118);
        shadeW=std::clamp(w/9,92,114);
        camW=std::clamp(w/7,108,176);
        aspectW=std::clamp(w/9,88,112);
        settingsW=std::clamp(w/11,74,96);
        renderW=std::clamp(w/12,66,86);
        const int gap=6;
        lineX=w-bw-12;
        shadeX=lineX-shadeW-gap;
        camX=shadeX-camW-gap;
        aspectX=camX-aspectW-gap;
        settingsX=aspectX-settingsW-gap;
        renderX=settingsX-renderW-gap;
        syncX=w-bw-12;
        followX=syncX-bw;
        autoX=followX-bw;
        poseX=autoX-bw;
        rateX=poseX-bw;
    }
};
static void request(int code){
    std::ofstream(sessionDir/("request"+std::to_string(code))).put('1');
}
static void drawBar(HWND parent,HDC dc){
    RECT rc;GetClientRect(parent,&rc);
    int w=rc.right,y=rc.bottom-barHeight;
    if(w<1||y<0)return;
    BarLayout lay(w);
    HDC mem=CreateCompatibleDC(dc);
    HBITMAP bitmap=CreateCompatibleBitmap(dc,w,barHeight);
    auto old=SelectObject(mem,bitmap);
    SetBkMode(mem,TRANSPARENT);
    auto rect=[&](int x,int top,int right,int bottom,COLORREF color){
        RECT r{x,top,right,bottom};auto brush=CreateSolidBrush(color);
        FillRect(mem,&r,brush);DeleteObject(brush);
    };
    auto font=CreateFontW(-15,0,0,0,FW_SEMIBOLD,0,0,0,DEFAULT_CHARSET,0,0,CLEARTYPE_QUALITY,0,L"Segoe UI");
    auto oldFont=SelectObject(mem,font);
    auto text=[&](std::wstring s,int left,int top,int right,COLORREF color,bool center=false){
        RECT r{left,top,right,top+26};SetTextColor(mem,color);
        DrawTextW(mem,s.c_str(),-1,&r,DT_SINGLELINE|DT_VCENTER|DT_END_ELLIPSIS|DT_NOPREFIX|(center?DT_CENTER:DT_LEFT));
    };
    auto white=RGB(239,243,248),gray=RGB(157,168,182),mint=RGB(77,226,181);
    rect(0,0,w,barHeight,RGB(28,31,38));
    rect(12,8,48,36,RGB(53,60,71));
    text(playing?L"Ⅱ":L"▶",12,9,48,white,true);
    text(std::to_wstring(int(displayFps+.5))+L" FPS",52,9,114,white);
    text(std::to_wstring(shown)+L" / "+std::to_wstring(last),116,9,194,white);
    text(L"●  "+statusText,196,9,lay.renderX-6,progress<0?RGB(255,160,90):mint);
    const bool renderOpen=renderWindow.isVisible()||renderWindow.progress.active;
    rect(lay.renderX,8,lay.renderX+lay.renderW,36,renderOpen?RGB(24,114,94):RGB(32,76,72));
    text(renderWindow.progress.active?L"Render...":L"Render",lay.renderX,9,lay.renderX+lay.renderW,renderOpen?white:mint,true);
    const bool settingsOpen=settingsWindow.isVisible();
    const bool settingsCustom=(renderSettings!=RenderSettings{});
    rect(lay.settingsX,8,lay.settingsX+lay.settingsW,36,settingsOpen?RGB(24,91,77):RGB(49,55,66));
    text(settingsCustom?L"Settings •":L"Settings",lay.settingsX,9,lay.settingsX+lay.settingsW,(settingsOpen||settingsCustom)?mint:white,true);
    rect(lay.aspectX,8,lay.aspectX+lay.aspectW,36,RGB(49,55,66));
    text(locked?L"Render ratio":L"Free ratio",lay.aspectX,9,lay.aspectX+lay.aspectW,locked?mint:white,true);
    rect(lay.camX,8,lay.camX+lay.camW,36,RGB(49,55,66));
    if(!cameraNames.empty())text(cameraNames[selectedCamera],lay.camX+10,9,lay.camX+lay.camW-28,white);
    text(L"▾",lay.camX+lay.camW-22,9,lay.camX+lay.camW-4,gray);
    rect(lay.shadeX,8,lay.shadeX+lay.shadeW,36,shading?RGB(24,91,77):RGB(55,60,70));
    text(shading?L"Shading ON":L"Shading OFF",lay.shadeX,9,lay.shadeX+lay.shadeW,shading?mint:white,true);
    rect(lay.lineX,8,w-12,36,lines?RGB(24,91,77):RGB(55,60,70));
    std::wstring lineLabel=lines?L"Line  GPU":L"Line  OFF";
    if(lines&&vectorLines)lineLabel=lineCount<0?L"Vector error":lineCount<last-first+1?L"Vec "+std::to_wstring(lineCount)+L"/"+std::to_wstring(last-first+1):L"Line  Vector";
    if(lines&&exactLines)lineLabel=lineCount<0?L"Line error":lineCount<last-first+1?L"Line "+std::to_wstring(lineCount)+L"/"+std::to_wstring(last-first+1):L"Line  Exact";
    if(lines&&lineWaiting&&lineCount>=0)lineLabel=vectorLines?L"Vec loading":L"Line loading";
    text(lineLabel,lay.lineX,9,w-12,lines?mint:white,true);
    int pos=16+int((w-32)*double(shown-first)/std::max(1,last-first));
    rect(16,46,w-16,50,RGB(72,79,93));rect(16,46,pos,50,mint);rect(pos-4,42,pos+4,54,white);
    text(L"Animation Sync",15,59,144,gray);
    int end=lay.rateX-56;
    rect(143,70,end,75,RGB(72,79,93));rect(143,70,143+(end-143)*std::max(progress,0)/100,75,mint);
    text(progress<0?L"Error":std::to_wstring(progress)+L"%",end+9,59,end+58,white);
    rect(lay.rateX,58,lay.poseX-5,86,limit?RGB(24,91,77):RGB(49,55,66));
    text(limit?L"Scene FPS":L"Uncapped",lay.rateX,59,lay.poseX-5,limit?mint:white,true);
    text(livePose?L"Pose ON":L"Pose OFF",lay.poseX,59,lay.autoX,livePose?mint:gray,true);
    text(autoSync?L"Auto ON":L"Auto OFF",lay.autoX,59,lay.followX,autoSync?mint:gray,true);
    text(follow?L"Follow ON":L"Follow OFF",lay.followX,59,lay.syncX,follow?mint:gray,true);
    text(L"Sync  ▾",lay.syncX,59,w-12,white,true);
    BitBlt(dc,0,y,w,barHeight,mem,0,0,SRCCOPY);
    SelectObject(mem,oldFont);DeleteObject(font);SelectObject(mem,old);
    DeleteObject(bitmap);DeleteDC(mem);
}
static void drawCompileOverlay(HWND parent,HDC dc){
    if(!compileOverlay.active)return;
    RECT rc;GetClientRect(parent,&rc);
    int w=rc.right,h=rc.bottom-barHeight;
    if(w<1||h<1)return;
    HDC mem=CreateCompatibleDC(dc);
    HBITMAP bmp=CreateCompatibleBitmap(dc,w,h);
    auto oldBmp=SelectObject(mem,bmp);
    SetBkMode(mem,TRANSPARENT);
    auto fill=[&](int l,int t,int r,int b,COLORREF c){
        RECT rr{l,t,r,b};auto br=CreateSolidBrush(c);FillRect(mem,&rr,br);DeleteObject(br);
    };
    fill(0,0,w,h,RGB(18,21,26));
    int cardW=std::min(w-48,540),cardH=std::min(h-36,220);
    int cx=(w-cardW)/2,cy=(h-cardH)/2;
    fill(cx-1,cy-1,cx+cardW+1,cy+cardH+1,RGB(56,64,78));
    fill(cx,cy,cx+cardW,cy+cardH,RGB(28,31,38));
    auto mkFont=[&](int sz,int wt){
        return CreateFontW(-sz,0,0,0,wt,0,0,0,DEFAULT_CHARSET,0,0,CLEARTYPE_QUALITY,0,L"Malgun Gothic");
    };
    HFONT fTitle=mkFont(20,FW_BOLD),fBody=mkFont(14,FW_SEMIBOLD),fSub=mkFont(12,FW_NORMAL);
    auto drawTxt=[&](HFONT f,const std::wstring& s,int l,int t,int r,int b,COLORREF c,UINT fl=DT_CENTER){
        auto of=SelectObject(mem,f);SetTextColor(mem,c);
        RECT rr{l,t,r,b};DrawTextW(mem,s.c_str(),-1,&rr,DT_SINGLELINE|DT_VCENTER|DT_END_ELLIPSIS|DT_NOPREFIX|fl);
        SelectObject(mem,of);
    };
    const COLORREF white=RGB(239,243,248),gray=RGB(157,168,182),muted=RGB(115,126,142),mint=RGB(77,226,181);
    const wchar_t* dots[]={L".",L"..",L"..."};
    std::wstring heading=std::wstring(L"DX12 셰이더 컴파일 중")+dots[(compileOverlay.tick/4u)%3u];
    drawTxt(fTitle,heading,cx+24,cy+22,cx+cardW-24,cy+52,white);
    drawTxt(fSub,L"최초 설치·업데이트 후 1회만 진행되며 완료 후 캐시로 즉시 실행됩니다.",cx+24,cy+54,cx+cardW-24,cy+76,gray);
    int barL=cx+36,barR=cx+cardW-36,barT=cy+92,barB=cy+108,barW=std::max(1,barR-barL);
    fill(barL,barT,barR,barB,RGB(48,54,66));
    uint32_t tot=compileOverlay.total,dn=std::min(compileOverlay.done,tot);
    int pct=tot>0u?int((dn*100u)/tot):0;
    int fillW=tot>0u?int((int64_t(barW)*dn)/tot):0;
    if(fillW>0)fill(barL,barT,barL+fillW,barB,mint);
    int remW=barW-fillW;
    if(remW>8){
        int pulseW=std::min(remW,std::max(36,barW/6));
        int span=std::max(1,remW-pulseW+1);
        int off=int((compileOverlay.tick*10u)%uint32_t(span));
        fill(barL+fillW+off,barT,barL+fillW+off+pulseW,barB,RGB(46,138,118));
    }
    std::wstring stat;
    if(tot>0u){
        stat=std::to_wstring(dn)+L" / "+std::to_wstring(tot)+L"  ("+std::to_wstring(pct)+L"%)";
        if(compileOverlay.threads>0u)stat+=L"   •   멀티스레드 "+std::to_wstring(compileOverlay.threads)+L"개";
    }else{
        stat=L"DX12 디바이스 초기화 중";
    }
    stat+=L"   •   "+std::to_wstring(compileOverlay.elapsedSec)+L"초";
    drawTxt(fBody,stat,cx+24,cy+118,cx+cardW-24,cy+144,mint);
    std::wstring shLine=compileOverlay.currentShader.empty()?L"파이프라인 준비 중...":(L"현재 컴파일: "+compileOverlay.currentShader);
    drawTxt(fSub,shLine,cx+24,cy+146,cx+cardW-24,cy+168,white);
    drawTxt(fSub,L"Esc 키를 누르면 취소합니다",cx+24,cy+cardH-32,cx+cardW-24,cy+cardH-12,muted);
    DeleteObject(fTitle);DeleteObject(fBody);DeleteObject(fSub);
    BitBlt(dc,0,0,w,h,mem,0,0,SRCCOPY);
    SelectObject(mem,oldBmp);DeleteObject(bmp);DeleteDC(mem);
}
static void paintBar(HWND hwnd){
    RECT r;GetClientRect(hwnd,&r);r.top=r.bottom-barHeight;
    InvalidateRect(hwnd,&r,FALSE);
}
static void placeViewport(HWND hwnd){
    RECT r;GetClientRect(hwnd,&r);
    int w=std::max(1L,r.right),h=std::max(1L,r.bottom-barHeight);
    int dw=w,dh=h;
    if(locked){
        dw=std::min(w,std::max(1,int(h*renderAspect+.5)));
        dh=std::min(h,std::max(1,int(w/renderAspect+.5)));
    }
    int x=(w-dw)/2,y=(h-dh)/2;
    imageArea={x,y,x+dw,y+dh};
    if(viewport)MoveWindow(viewport,x,y,dw,dh,TRUE);
    InvalidateRect(hwnd,nullptr,TRUE);
}
static void controlClick(HWND hwnd,int x,int y,int w){
    BarLayout lay(w);
    if(y<39&&x>=lay.renderX&&x<lay.renderX+lay.renderW){
        renderWindow.toggle();
        paintBar(hwnd);
        return;
    }
    if(renderWindow.progress.active)return;
    if(y<39&&x<52)playing=!playing;
    else if(y<39&&x>=lay.lineX&&x<=w-12){lines=!lines;if(!lines&&!shading)shading=true;}
    else if(y<39&&x>=lay.shadeX&&x<lay.shadeX+lay.shadeW){shading=!shading;if(!shading&&!lines)lines=true;}
    else if(y<39&&x>=lay.camX&&x<lay.camX+lay.camW){
        HMENU menu=CreatePopupMenu();
        for(int i=0;i<int(cameraNames.size());++i)
            AppendMenuW(menu,MF_STRING|(i==selectedCamera?MF_CHECKED:0),i+1,cameraNames[i].c_str());
        POINT pt;GetCursorPos(&pt);
        int id=TrackPopupMenu(menu,TPM_RETURNCMD|TPM_BOTTOMALIGN,pt.x,pt.y,0,hwnd,nullptr);
        if(id)selectedCamera=id-1;
        DestroyMenu(menu);
    }else if(y<39&&x>=lay.aspectX&&x<lay.aspectX+lay.aspectW){
        locked=!locked;placeViewport(hwnd);
    }else if(y<39&&x>=lay.settingsX&&x<lay.settingsX+lay.settingsW){
        settingsWindow.toggle();
        paintBar(hwnd);
        return;
    }else if(y>=58&&x>=lay.syncX){
        HMENU menu=CreatePopupMenu();
        AppendMenuW(menu,MF_STRING,1,L"Update current frame");
        AppendMenuW(menu,MF_STRING,2,L"Update Maya time selection");
        AppendMenuW(menu,MF_STRING,3,L"Refresh playback range");
        AppendMenuW(menu,MF_STRING,4,L"Rebuild scene cache");
        POINT pt;GetCursorPos(&pt);
        AppendMenuW(menu,MF_SEPARATOR,0,nullptr);
        AppendMenuW(menu,MF_STRING|(vectorLines?MF_CHECKED:0),6,L"GPU Vector lines (CPU edge preparation)");
        AppendMenuW(menu,MF_STRING|(exactLines?MF_CHECKED:0),5,L"Exact Pencil lines (slow CPU cache)");
        int id=TrackPopupMenu(menu,TPM_RETURNCMD|TPM_BOTTOMALIGN,pt.x,pt.y,0,hwnd,nullptr);
        if(id==5){exactLines=!exactLines;vectorLines=!exactLines&&requiredLineMode==1;lines=true;}
        else if(id==6){exactLines=false;vectorLines=requiredLineMode==1||!vectorLines;lines=true;}
        else if(id)request(id);
        DestroyMenu(menu);
    }else if(y>=58&&x>=lay.poseX){
        if(x<lay.autoX)livePose=!livePose;
        else if(x<lay.followX)autoSync=!autoSync;
        else follow=!follow;
        std::ofstream out(sessionDir/"settings.tmp");
        out<<livePose<<" "<<autoSync<<" "<<follow;
        out.close();
        MoveFileExW((sessionDir/"settings.tmp").c_str(),(sessionDir/"settings").c_str(),MOVEFILE_REPLACE_EXISTING);
    }else if(y>=58&&y<86&&x>=lay.rateX){
        limit=limit?0:sceneRate;
    }else if(y>=39&&y<58){seeking=true;SetCapture(hwnd);}
    dirty=true;paintBar(hwnd);
}
