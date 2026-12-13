#pragma once
// Parent paints the toolbar. The DXGI swap chain owns only the child viewport.
static constexpr int barHeight=92;
static HWND viewport=nullptr;
static double renderAspect=1;
static bool locked=true,videoSeek=false;
static RECT imageArea{};
static int lineCount=0,requiredLineMode=0;
static bool lineWaiting=false;
static bool vectorLines=false,exactLines=false,lines=false,autoSync=true,livePose=true,follow=false,seeking=false;
static int selectedCamera=0,progress=100,shown=0;
static std::vector<std::wstring> cameraNames;
static Path sessionDir;
static double displayFps=0;
static std::wstring statusText=L"Loading";
static int buttonWidth(int w){return std::clamp(w/8,88,138);}
static void request(int code){
    std::ofstream(sessionDir/("request"+std::to_string(code))).put('1');
}
static void drawBar(HWND parent,HDC dc){
    RECT rc;GetClientRect(parent,&rc);
    int w=rc.right,y=rc.bottom-barHeight,bw=buttonWidth(w);
    if(w<1||y<0)return;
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
    rect(12,8,50,36,RGB(53,60,71));
    text(playing?L"Ⅱ":L"▶",12,9,50,white,true);
    text(std::to_wstring(int(displayFps+.5))+L" FPS",66,9,150,white);
    text(std::to_wstring(shown)+L" / "+std::to_wstring(last),156,9,290,white);
    int aspectX=w-4*bw-12;
    text(L"●  "+statusText,274,9,aspectX-4,progress<0?RGB(255,160,90):mint);
    rect(aspectX,8,aspectX+bw-7,36,RGB(49,55,66));
    text(locked?L"Render ratio":L"Free ratio",aspectX,9,aspectX+bw-7,locked?mint:white,true);
    int x=w-3*bw-12;
    rect(x,8,x+2*bw-7,36,RGB(49,55,66));
    if(!cameraNames.empty())text(cameraNames[selectedCamera],x+10,9,x+2*bw-36,white);
    text(L"▾",x+2*bw-29,9,x+2*bw-7,gray);
    rect(x+2*bw,8,w-12,36,lines?RGB(24,91,77):RGB(55,60,70));
    std::wstring lineLabel=lines?L"Line  GPU":L"Line  OFF";
    if(lines&&vectorLines)lineLabel=lineCount<0?L"Vector error":lineCount<last-first+1?L"Vec "+std::to_wstring(lineCount)+L"/"+std::to_wstring(last-first+1):L"Line  Vector";
    if(lines&&exactLines)lineLabel=lineCount<0?L"Line error":lineCount<last-first+1?L"Line "+std::to_wstring(lineCount)+L"/"+std::to_wstring(last-first+1):L"Line  Exact";
    if(lines&&lineWaiting&&lineCount>=0)lineLabel=vectorLines?L"Vec loading":L"Line loading";
    text(lineLabel,x+2*bw,9,w-12,lines?mint:white,true);
    int pos=16+int((w-32)*double(shown-first)/std::max(1,last-first));
    rect(16,46,w-16,50,RGB(72,79,93));rect(16,46,pos,50,mint);rect(pos-4,42,pos+4,54,white);
    text(L"Animation Sync",15,59,144,gray);
    int rateX=w-5*bw-12;
    int end=rateX-56;
    rect(143,70,end,75,RGB(72,79,93));rect(143,70,143+(end-143)*std::max(progress,0)/100,75,mint);
    text(progress<0?L"Error":std::to_wstring(progress)+L"%",end+9,59,end+58,white);
    rect(rateX,58,rateX+bw-5,86,limit?RGB(24,91,77):RGB(49,55,66));
    text(limit?L"Scene FPS":L"Uncapped",rateX,59,rateX+bw-5,limit?mint:white,true);
    end+=bw;
    text(livePose?L"Pose ON":L"Pose OFF",end+56,59,end+56+bw,livePose?mint:gray,true);
    text(autoSync?L"Auto ON":L"Auto OFF",end+56+bw,59,end+56+2*bw,autoSync?mint:gray,true);
    text(follow?L"Follow ON":L"Follow OFF",end+56+2*bw,59,end+56+3*bw,follow?mint:gray,true);
    text(L"Sync  ▾",w-bw-12,59,w-12,white,true);
    BitBlt(dc,0,y,w,barHeight,mem,0,0,SRCCOPY);
    SelectObject(mem,oldFont);DeleteObject(font);SelectObject(mem,old);
    DeleteObject(bitmap);DeleteDC(mem);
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
    int bw=buttonWidth(w);
    if(y<39&&x<55)playing=!playing;
    else if(y<39&&x>=w-bw-12)lines=!lines;
    else if(y<39&&x>=w-3*bw-12){
        HMENU menu=CreatePopupMenu();
        for(int i=0;i<int(cameraNames.size());++i)
            AppendMenuW(menu,MF_STRING|(i==selectedCamera?MF_CHECKED:0),i+1,cameraNames[i].c_str());
        POINT pt;GetCursorPos(&pt);
        int id=TrackPopupMenu(menu,TPM_RETURNCMD|TPM_BOTTOMALIGN,pt.x,pt.y,0,hwnd,nullptr);
        if(id)selectedCamera=id-1;
        DestroyMenu(menu);
    }else if(y<39&&x>=w-4*bw-12){
        locked=!locked;placeViewport(hwnd);
    }else if(y>=58&&x>=w-bw-12){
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
    }else if(y>=58&&x>=w-4*bw-12){
        if(x<w-3*bw-12)livePose=!livePose;
        else if(x<w-2*bw-12)autoSync=!autoSync;
        else follow=!follow;
        std::ofstream out(sessionDir/"settings.tmp");
        out<<livePose<<" "<<autoSync<<" "<<follow;
        out.close();
        MoveFileExW((sessionDir/"settings.tmp").c_str(),(sessionDir/"settings").c_str(),MOVEFILE_REPLACE_EXISTING);
    }else if(y>=58&&y<86&&x>=w-5*bw-12){
        limit=limit?0:sceneRate;
    }else if(y>=39&&y<58){seeking=true;SetCapture(hwnd);}
    dirty=true;paintBar(hwnd);
}
