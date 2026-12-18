# -*- coding: utf-8 -*-
"""Fixed-widget Qt6 inspector for Brush Studio. The UI never owns render state."""
import importlib.util
from pathlib import Path
from maya import cmds as c
from maya.api import OpenMaya as om
from maya.OpenMayaUI import MQtUtil
from PySide6 import QtWidgets as W, QtGui as G, QtCore as Q
import shiboken6

spec=importlib.util.spec_from_file_location('_studio_model',str(Path(__file__).with_name('setmodel.py')))
m=importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
Qt=Q.Qt
NAME='AozoraBrushSets13'  # Match earlier launchers so dropping this closes their old panel.
LIST_NAME='ReaPencilBrushStudioList'
LIST_WORKSPACE='reaPencilBrushStudioListWorkspaceControl'
INSPECTOR_WORKSPACE='reaPencilBrushStudioInspectorWorkspaceControl'
_list_widget_ref=None
_inspector_widget_ref=None
_pending_inspector_studio=None
ACCENT=['#f3b579','#70c9c1','#aab9fa','#ffda77']
PAGES=['브러시 재질','Hatch','Hatch Shadow','Highlight']
PATTERN_KEYS=('HatchPattern','ShadowPattern','HighPattern')
CSS="""
QWidget#AozoraBrushSets13,QWidget#ReaPencilBrushStudioList {background:#2a2c30;color:#e6e8eb;}
QWidget {color:#e6e8eb;font-size:13px;font-family:"Malgun Gothic","Segoe UI";outline:0;}
QLabel {background:transparent;border:none;}
QLabel#brand {font:600 19px "Segoe UI"; color:white;}
QLabel#listbrand {font:600 16px "Segoe UI"; color:white;}
QLabel#small {font:600 11px "Segoe UI"; color:#a0a5ae;}
QLabel#setbadge {font:600 12px "Segoe UI"; color:#70c9c1; background:#202226; border:1px solid #3c424b; border-radius:4px; padding:2px 8px;}
QLabel#count {font:600 12px "Segoe UI"; color:#a6b2be;}
QLabel#sub {font-weight:600; color:#ebedef;}
QLabel#tip {font-size:12px;color:#b0b9c4;}
QLabel:disabled {color:#80838b;}
QPushButton {border:1px solid #4a4d53;background:#404349;min-height:26px;border-radius:4px;padding:0 6px;}
QPushButton:hover {background:#50555e;border-color:#656b76;}
QPushButton:pressed {background:#313339;}
QPushButton:disabled {color:#80838b;background:#35373c;border-color:#404348;}
QPushButton#plus {font-size:17px;}
QPushButton#arrow {border:none;background:transparent;color:#7ec8e3;font-size:15px;font-weight:700;min-height:24px;padding:0;}
QPushButton#arrow:hover {color:#b8ebff;background:#363a42;border-radius:3px;}
QPushButton#arrow:disabled {color:#555a63;background:transparent;}
QListWidget {background:#202225;border:1px solid #151719;border-radius:4px;padding:3px;show-decoration-selected:1;}
QListWidget::item {height:26px;padding:0 6px;border-radius:3px;}
QListWidget::item:hover {background:#333d47;}
QListWidget::item:selected {background:#3e7394;color:#fff;}
QListWidget#FailureList {font-size:12px;border-color:#715244;}
QListWidget#FailureList::item {height:42px;padding:0 7px;}
QPushButton#FailureToggle {text-align:left;color:#ffbd91;font-weight:600;background:#423631;border-color:#624c40;}
QPushButton#FailureToggle:hover {background:#554339;}
QScrollArea,QStackedWidget,QWidget#page {background:transparent;border:0;}
QFrame#line {background:#44474c;min-height:1px;max-height:1px;border:0;}
QComboBox,QDoubleSpinBox {background:#202226;min-height:25px;border:1px solid #494d53;border-radius:3px;padding:0 5px;selection-background-color:#326489;}
QComboBox:disabled,QDoubleSpinBox:disabled {color:#888b93;background:#25272b;border-color:#35373c;}
QComboBox:focus,QDoubleSpinBox:focus {border-color:#7aaac0;}
QComboBox QAbstractItemView {background:#25272b;selection-background-color:#386989;color:#eee;}
QSlider::groove:horizontal {height:4px;background:#1a1c1f;border-radius:2px;}
QSlider::handle:horizontal {width:12px;height:12px;margin:-4px 0;background:#e2e6ea;border-radius:6px;}
QSlider::handle:disabled:horizontal {background:#767b82;}
QSlider::sub-page:disabled:horizontal {background:#555860;}
QScrollBar:vertical {background:#242629;width:8px;border:0;margin:0;}
QScrollBar::handle:vertical {background:#5a5f66;border-radius:4px;min-height:22px;}
QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical {height:0;}
QScrollBar::add-page:vertical,QScrollBar::sub-page:vertical {background:none;}
"""


def _brush_icon():
    icon_file = Path(__file__).resolve().parent.parent.parent / 'icons' / 'brush_studio.png'
    if icon_file.is_file():
        return G.QIcon(str(icon_file))
    pm = G.QPixmap(32, 32)
    pm.fill(Qt.transparent)
    p = G.QPainter(pm)
    p.setRenderHint(G.QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    for i, color in enumerate(ACCENT):
        x, y = 6 - i * 1.5, 3 + i * 6.5
        p.setBrush(G.QColor(color))
        p.drawPolygon(G.QPolygonF([Q.QPointF(x, y + 5), Q.QPointF(x + 4, y), Q.QPointF(x + 23, y - 2), Q.QPointF(x + 19, y + 3)]))
    p.end()
    return G.QIcon(pm)


def layout(vertical, parent=None, gap=6, margin=0):
    box=(W.QVBoxLayout if vertical else W.QHBoxLayout)(parent)
    box.setContentsMargins(margin,margin,margin,margin)
    box.setSpacing(gap)
    return box


def label(text,style=''):
    w=W.QLabel(text)
    w.setTextFormat(Qt.PlainText)
    w.setObjectName(style)
    return w


def button(text,fn,tip='',width=None):
    w=W.QPushButton(text)
    w.setAutoDefault(False)
    w.setToolTip(tip)
    w.setCursor(Qt.PointingHandCursor)
    if width:
        w.setFixedWidth(width)
    w.clicked.connect(lambda checked=False:fn())
    return w


def strip():
    l=W.QFrame()
    l.setObjectName('line')
    l.setFixedHeight(1)
    return l


class Mark(W.QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedSize(30,29)

    def paintEvent(self,event):
        p=G.QPainter(self)
        p.setRenderHint(G.QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        for i,color in enumerate(ACCENT):
            x,y=6-i*1.5,3+i*6.5
            p.setBrush(G.QColor(color))
            p.drawPolygon(G.QPolygonF([Q.QPointF(x,y+5),Q.QPointF(x+4,y),Q.QPointF(x+23,y-2),Q.QPointF(x+19,y+3)]))
        p.end()


class Switch(W.QAbstractButton):
    def __init__(self,i):
        super().__init__()
        self.setCheckable(True)
        self.setFixedSize(34,22)
        self.setCursor(Qt.PointingHandCursor)
        self.setAccessibleName(PAGES[i]+' 활성')
        self.setToolTip(PAGES[i]+' 켜기 / 끄기')
        self.accent=ACCENT[i]

    def paintEvent(self,e):
        p=G.QPainter(self)
        p.setRenderHint(G.QPainter.Antialiasing)
        on=self.isChecked()
        if not self.isEnabled():p.setOpacity(.45)
        p.setPen(Qt.NoPen)
        p.setBrush(G.QColor(self.accent if on else '#5e626a'))
        p.drawRoundedRect(Q.QRectF(0,2,34,18),9,9)
        p.setBrush(G.QColor('#25282e' if on else '#e7e8eb'))
        p.drawEllipse(Q.QRectF(19 if on else 3,5,12,12))
        p.end()


class Combo(W.QComboBox):
    def wheelEvent(self,e):
        e.ignore()


class Spin(W.QDoubleSpinBox):
    def wheelEvent(self,e):
        e.ignore()


class Scale(W.QSlider):
    def wheelEvent(self,e):
        e.ignore()


class Editor:
    """Re-use the same widgets for every set. No signal ever deletes its sender."""
    def __init__(self,ui,i,box,key,text,limits=None,choices=None):
        self.ui,self.key=ui,key
        self.names=choices
        row=layout(False,gap=8)
        self.box=W.QWidget()
        self.box.setLayout(row)
        box.addWidget(self.box)
        caption=label(text)
        caption.setFixedWidth(116)
        caption.setToolTip(key)
        row.addWidget(caption)
        if choices:
            self.input=Combo()
            self.input.addItems(choices)
            self.input.activated.connect(lambda index:ui.value(key,index))
        elif not limits:
            self.input=button('',lambda:ui.color(key),'색 편집')
        else:
            _,lo,hi=limits
            self.input=Spin()
            self.input.setButtonSymbols(W.QAbstractSpinBox.NoButtons)
            self.input.setDecimals(4 if key.endswith(('Spread','Size','Unit','Radius')) else 3)
            self.input.setRange(lo,hi)
            self.input.setKeyboardTracking(False)
            self.input.setSingleStep(.01 if hi<=6 else 1)
            if key=='OutlineSeed':
                self.input.setDecimals(0)
                self.input.setSingleStep(1)
            elif key=='PencilGrainScale':
                self.input.setSingleStep(.1)
            elif key in ('OutlineWidth','OutlineOffset','OutlineSpacing','OutlineWobble'):
                self.input.setDecimals(2)
                self.input.setSingleStep(.1)
            self.input.setFixedWidth(92)
            self.input.setAlignment(Qt.AlignRight|Qt.AlignVCenter)
            self.bar=Scale(Qt.Horizontal)
            self.bar.setRange(0,2000)
            self.bar.setStyleSheet('QSlider::sub-page:horizontal {background:'+ACCENT[i]+';border-radius:2px;} QSlider::sub-page:disabled:horizontal{background:#555860;}')
            self.bar.sliderPressed.connect(ui.start_slide)
            self.bar.sliderReleased.connect(ui.stop_slide)
            self.bar.valueChanged.connect(self.slide)
            self.input.valueChanged.connect(self.typed)
            self.low,self.high=lo,hi
            self.left,self.right=lo,hi
            row.addWidget(self.bar,1)
        row.addWidget(self.input,0 if limits else 1)
        self.input.setObjectName(key)
        self.input.setToolTip(key)

    def slide(self,x):
        if self.ui.busy:return
        with Q.QSignalBlocker(self.input):
            self.input.setValue(self.left+(self.right-self.left)*x/2000.)
        self.ui.value(self.key,self.input.value())

    def typed(self,val):
        if not self.ui.busy:
            self.ui.value(self.key,val)
            self.update(val)

    def update(self,val):
        with Q.QSignalBlocker(self.input):
            if self.names:
                self.input.setCurrentIndex(int(val))
            elif hasattr(self,'bar'):
                if self.high>=10000:
                    limit={'BrushSize':1,'HatchUnit':1,'ShadowUnit':1,'HighUnit':.25,'NormalRadius':4,
                           'Seed':100,'CastDistance':25,'WashSpan':8}.get(self.key,5)
                    self.right=min(self.high,max(limit,abs(val)*2.5))
                    self.left=max(self.low,-self.right) if self.low<0 else self.low
                self.input.setValue(val)
                with Q.QSignalBlocker(self.bar):
                    self.bar.setValue(round((val-self.left)/(self.right-self.left)*2000))
            else:
                rgb=[max(0,min(255,round(max(0,x)**(1/2.2)*255))) for x in val[0]]
                self.input.setStyleSheet('QPushButton {background:rgb(%d,%d,%d);} QPushButton:disabled {background:#37393d;}'%tuple(rgb))


class SetsWindow(W.QWidget):
    def __init__(self,parent=None,studio=None,on_sync=None):
        super().__init__(parent)
        self.setObjectName(NAME)
        self.setWindowTitle('Brush Studio  •  Sets')
        self.setWindowIcon(_brush_icon())
        self.setAttribute(Qt.WA_StyledBackground,True)
        self.setSizePolicy(W.QSizePolicy.Expanding,W.QSizePolicy.Expanding)
        self.setMinimumWidth(0)
        self.setStyleSheet(CSS)
        self.busy=True
        self.closing=False
        self.sliding=False
        self.jobs=[]
        self.undo_events=[]
        self.studio=studio
        self.studio_uuid=(c.ls(studio,uuid=True)[0] if (studio and not m.is_virtual_studio(studio) and c.objExists(studio)) else None)
        self.names=[]
        self.setname=self.node=None
        self._on_sync=on_sync
        self.reports={}
        self.report_key=None
        self.page=0
        self.inputs={}
        self.tabs=[]
        self.switches=[]
        self.lights=[]
        self.timer=Q.QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.refresh)
        body=layout(True,self,8,10)
        head=layout(False,gap=8)
        head.addWidget(Mark())
        head.addWidget(label('Brush Studio','brand'))
        self.studio_badge=label('','setbadge')
        head.addWidget(self.studio_badge)
        head.addWidget(label('SETS   /   1.8','small'))
        head.addStretch()
        self.convert_button=button('기존 효과 가져오기',self.convert,'1.x 브러시와 빗금이 있는 메시를 셋으로 변환')
        head.addWidget(self.convert_button)
        head.addWidget(button('새로고침',self.refresh,'씬의 셋과 메시 목록 갱신'))
        body.addLayout(head)
        lists=layout(False,gap=10)
        body.addLayout(lists)
        for side in range(2):
            col=layout(True,gap=5)
            lists.addLayout(col,5 if side==0 else 7)
            h=layout(False)
            h.addWidget(label('셋' if side==0 else '소속 메시','sub'))
            num=label('0','count')
            h.addWidget(num)
            h.addStretch()
            h.addWidget(label('더블클릭  ·  '+('이름 변경' if side==0 else '씬에서 선택'),'tip'))
            col.addLayout(h)
            w=W.QListWidget()
            w.setMinimumHeight(112)
            w.setMaximumHeight(165)
            w.setSizePolicy(W.QSizePolicy.Ignored,W.QSizePolicy.Preferred)
            w.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            w.setTextElideMode(Qt.ElideMiddle)
            col.addWidget(w)
            r=layout(False,gap=4)
            col.addLayout(r)
            if not side:
                self.setlist,self.setcount=w,num
                w.setObjectName('SetList')
                w.currentRowChanged.connect(self.pick)
                w.itemDoubleClicked.connect(lambda *_:self.rename_set())
                self.plus=button('+',self.new_set,'빈 셋 추가')
                self.minus=button('−',self.erase,'셋 삭제 및 기존 재질 복원',37)
                self.up=button('↑',lambda:self.shift(-1),'셋 위로',37)
                self.down=button('↓',lambda:self.shift(1),'셋 아래로',37)
                for x in (self.plus,self.minus,self.up,self.down):
                    x.setObjectName('plus')
                    r.addWidget(x)
            else:
                self.meshlist,self.meshcount=w,num
                w.setObjectName('MeshList')
                w.setSelectionMode(W.QAbstractItemView.ExtendedSelection)
                w.itemDoubleClicked.connect(lambda *_:self.select_mesh())
                w.itemSelectionChanged.connect(self.buttons)
                self.addbtn=button('＋   선택 추가',self.add_mesh,'Maya에서 선택한 메시 추가')
                self.pickbtn=button('씬에서 선택',self.select_mesh,'목록에서 고른 메시 또는 전체 선택')
                self.subbtn=button('−',self.remove_mesh,'목록에서 고른 메시를 셋에서 제외',42)
                self.subbtn.setObjectName('plus')
                r.addWidget(self.addbtn,5)
                r.addWidget(self.pickbtn,4)
                r.addWidget(self.subbtn)
        body.setStretch(1,1)
        self.failure_panel(body)
        tabs=layout(False,gap=3)
        body.addLayout(tabs)
        self.stack=W.QStackedWidget()
        self.stack.setMinimumHeight(130)
        self.stack.setSizePolicy(W.QSizePolicy.Ignored,W.QSizePolicy.Ignored)
        body.addWidget(self.stack,4)
        for i,title in enumerate(PAGES):
            frame=W.QFrame()
            frame.setObjectName('tab'+str(i))
            row=layout(False,frame,1,4)
            b=button(title,lambda j=i:self.tab(j))
            b.setSizePolicy(W.QSizePolicy.Ignored,W.QSizePolicy.Fixed)
            row.addWidget(b,1)
            sw=Switch(i)
            sw.clicked.connect(lambda checked=False,j=i:self.toggle(j,self.switches[j].isChecked()))
            row.addWidget(sw)
            self.switches.append(sw)
            self.tabs.append((frame,b))
            # Leave space for the longer labels even at minimum window width.
            tabs.addWidget(frame,(124,95,150,126)[i])
            scroll=W.QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            pane=W.QWidget()
            pane.setObjectName('page')
            scroll.setWidget(pane)
            col=layout(True,pane,6)
            col.setContentsMargins(1,0,10,4)
            self.page_contents(i,col)
            col.addStretch()
            self.stack.addWidget(scroll)
        body.addWidget(strip())
        self.status=label('','tip')
        self.status.setWordWrap(True)
        body.addWidget(self.status)
        self.busy=False
        self.refresh()
        self._install_listeners()

    def _install_listeners(self):
        if not self.undo_events:
            self.undo_events=[om.MEventMessage.addEventCallback(event,self.queue) for event in ('Undo','Redo')]
        if not self.jobs:
            for event in ('SceneOpened','NewSceneOpened','PostSceneRead','NameChanged'):
                if event in (c.scriptJob(listEvents=True) or []):
                    callback=self.new_scene if event in ('SceneOpened','NewSceneOpened') else self.queue
                    self.jobs.append(c.scriptJob(event=(event,callback)))

    def _remove_listeners(self):
        self.timer.stop()
        for j in self.jobs:
            try:
                if c.scriptJob(exists=j):
                    c.scriptJob(kill=j,force=True)
            except Exception:
                pass
        self.jobs.clear()
        for callback in self.undo_events:
            try:
                om.MMessage.removeCallback(callback)
            except Exception:
                pass
        self.undo_events.clear()

    def showEvent(self,event):
        super().showEvent(event)
        self.closing=False
        self._install_listeners()

    def _hide_or_close(self):
        try:
            if c.workspaceControl(INSPECTOR_WORKSPACE,q=True,exists=True):
                c.workspaceControl(INSPECTOR_WORKSPACE,e=True,visible=False)
                return
        except Exception:
            pass
        self.close()

    def new_scene(self,*_):
        self.reports.clear()
        self.report_key=None
        self.studio=None
        self.studio_uuid=None
        self.setname=None
        self.node=None
        self._hide_or_close()

    def failure_panel(self,body):
        # Keep all controls alive while a button or Qt list is dispatching a signal.
        self.failpanel=W.QWidget()
        self.failpanel.setObjectName('AddFailures')
        column=layout(True,self.failpanel,gap=4)
        row=layout(False,gap=5)
        column.addLayout(row)
        self.failtoggle=button('',self.toggle_failures,'실패 목록 펼치기 / 접기')
        self.failtoggle.setObjectName('FailureToggle')
        self.failstat=label('','tip')
        self.failselect=button('씬에서 선택',self.select_failed,'고른 실패 항목 또는 실패한 메시 전체를 선택합니다.')
        self.failretry=button('다시 시도',self.retry_failed,'고른 실패 항목 또는 실패한 메시 전체를 다시 추가합니다.')
        self.failclear=button('×',self.clear_failures,'현재 셋의 실패 목록만 지웁니다.',28)
        row.addWidget(self.failtoggle)
        row.addWidget(self.failstat,1)
        for b in (self.failselect,self.failretry,self.failclear):
            row.addWidget(b)
        self.faillist=W.QListWidget()
        self.faillist.setObjectName('FailureList')
        self.faillist.setAccessibleName('추가 실패 메시와 재질, 실패 원인')
        self.faillist.setSelectionMode(W.QAbstractItemView.ExtendedSelection)
        self.faillist.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.faillist.setTextElideMode(Qt.ElideRight)
        self.faillist.itemDoubleClicked.connect(lambda *_:self.select_failed())
        column.addWidget(self.faillist)
        body.addWidget(self.failpanel)
        self.failpanel.hide()

    def record_failures(self,result):
        # UUID keeps a report attached across set renames. A retry replaces the
        # attempted rows only, so unrelated failures remain available for repair.
        key=self.report_key
        report=self.reports.setdefault(key,{'rows':{},'open':True})
        rows=report['rows']
        for path in (*result['added'],*result['skipped']):
            rows.pop(path,None)
        for failure in result['failed']:
            rows[failure['mesh']]=failure
        report['added']=len(result['added'])
        if result['failed']:
            report['open']=True
        if not rows:
            self.reports.pop(key,None)

    def show_failures(self):
        report=self.reports.get(self.report_key)
        if not report:
            self.failpanel.hide()
            self.faillist.clear()
            return
        rows=report['rows']
        self.failtoggle.setText(('▾  ' if report['open'] else '▸  ')+'추가 실패 %d개'%len(rows))
        self.failstat.setText('이번에 추가 %d개'%report['added'])
        with Q.QSignalBlocker(self.faillist):
            self.faillist.clear()
            for path,failure in rows.items():
                name=path.rsplit('|',2)[-2] if path.count('|')>1 else path.lstrip('|')
                material=failure.get('material') or '재질 미확인'
                reason=str(failure['reason']).strip()
                item=W.QListWidgetItem(name+'   ·   '+material+'\n'+' '.join(reason.split()))
                item.setData(Qt.UserRole,path)
                item.setToolTip(path+'\n'+material+'\n'+reason)
                self.faillist.addItem(item)
        self.faillist.setFixedHeight(min(3,len(rows))*42+8)
        self.faillist.setVisible(report['open'])
        self.failpanel.show()

    def toggle_failures(self):
        report=self.reports.get(self.report_key)
        if report:
            report['open']=not report['open']
            self.show_failures()

    def clear_failures(self):
        self.reports.pop(self.report_key,None)
        self.show_failures()

    def failed_paths(self):
        report=self.reports.get(self.report_key)
        if not report:return []
        picked=[w.data(Qt.UserRole) for w in self.faillist.selectedItems()]
        return [p for p in (picked or report['rows']) if c.objExists(p)]

    def select_failed(self):
        paths=self.failed_paths()
        if paths:
            c.select(paths,replace=True)
        else:
            self.error('메시가 삭제되었거나 경로가 변경되었습니다.')

    def retry_failed(self):
        paths=self.failed_paths()
        if paths:
            self.add_paths(paths)
        else:
            self.error('다시 추가할 메시를 찾지 못했습니다. 씬에서 다시 선택하세요.')


    def outline_controls(self,i,col):
        # The original inside rim remains usable on the surface OSL shader.
        rim=Editor(self,i,col,'RimWidth','안쪽 선 폭',m.hatch.controls['RimWidth'])
        self.inputs['RimWidth']=rim
        tip='표면 안쪽에 그리는 기존 외곽선입니다. 바깥 외곽선은 포스트 프로세싱에서 실시간으로 설정합니다.'
        rim.input.setToolTip(tip)
        rim.bar.setToolTip(tip)

        head=layout(False,gap=9)
        head.addWidget(label('바깥 외곽선','sub'))
        head.addWidget(strip(),1)
        col.addLayout(head)
        row=layout(False,gap=6)
        b_open=button('포스트 프로세싱에서 설정…',self.open_post_outline,
                      'ReaPencil 포스트 프로세싱의 바깥 외곽선 패널을 엽니다.')
        b_send=button('현재 셋 메시 보내기',self.send_set_to_post_outline,
                      '이 셋의 소속 메시를 포스트 프로세싱 바깥 외곽선 대상으로 추가하고 켭니다.')
        row.addWidget(b_open,1)
        row.addWidget(b_send,1)
        col.addLayout(row)

    def open_post_outline(self):
        try:
            from reatoon import post_process
            post_process.open_outline_section()
        except Exception as exc:
            self.error(exc)

    def send_set_to_post_outline(self):
        try:
            from reatoon import post_process
            targets=list(self.paths) if self.paths else []
            post_process.open_outline_section(add_targets=targets, enable=True)
        except Exception as exc:
            self.error(exc)

    def pencil_controls(self,i,col):
        head=layout(False,gap=9)
        head.addWidget(label('연필 그림자   /   Pencil Shadow','sub'))
        head.addWidget(strip(),1)
        self.pencil_switch=Switch(i)
        self.pencil_switch.setObjectName('PencilEnabled')
        self.pencil_switch.setAccessibleName('연필 그림자 활성')
        self.pencil_switch.setToolTip('표면의 그늘과 다른 물체가 드리운 그림자를 연필로 채웁니다.')
        self.pencil_switch.clicked.connect(lambda on:self.perform(m.enable_pencil,self.setname,on))
        head.addWidget(self.pencil_switch)
        col.addLayout(head)

        self.pencil_options=W.QWidget()
        options=layout(True,self.pencil_options)
        col.addWidget(self.pencil_options)
        boundary=layout(False,gap=10)
        self.pencil_unified=W.QCheckBox('그림자 경계 통합')
        self.pencil_unified.setObjectName('PencilUnified')
        self.pencil_unified.setToolTip(
            '이 셋의 모든 직접광 그림자를 선택한 빛의 연필 그림자로 대체합니다.\n'
            '원본 그림자와 겹쳐 보려면 체크를 해제하세요.')
        self.pencil_unified.clicked.connect(lambda on:self.perform(m.unify_pencil,self.setname,on))
        boundary.addWidget(self.pencil_unified)
        self.boundary_hint=label('', 'tip')
        boundary.addWidget(self.boundary_hint,1)
        options.addLayout(boundary)
        presets=layout(False,gap=7)
        for tag,title in [('Soft','부드러운 연필'),('Pencil','연필'),('Dry','마른 붓')]:
            b=button(title,lambda key=tag:self.perform(m.pencil_preset,self.setname,key))
            b.setObjectName('PencilPreset'+tag)
            presets.addWidget(b,1)
        self.pencil_hatch=W.QCheckBox('빗금 / 무늬 중첩')
        self.pencil_hatch.setObjectName('PencilHatch')
        self.pencil_hatch.setToolTip('연필 위에 아래에서 선택한 무늬를 그립니다. 꺼도 무늬 설정은 유지됩니다.')
        self.pencil_hatch.clicked.connect(lambda on:self.value('PencilHatch',on))
        presets.addWidget(self.pencil_hatch)
        options.addLayout(presets)

        def edit(box,key,title,tip,items=None):
            editor=Editor(self,i,box,key,title,m.graph.PENCIL.get(key),items)
            self.inputs[key]=editor
            editor.input.setToolTip(tip)
            if hasattr(editor,'bar'):
                editor.bar.setToolTip(tip)
        edit(options,'PencilColor','연필 색','빗금의 잉크 색과 별개로 그림자 안쪽을 채울 색입니다.')
        edit(options,'PencilInkDensity','채움 농도','연필 색의 불투명도입니다. 0으로 내리면 연필 채움이 사라집니다.')
        edit(options,'PencilAmount','연필 효과','0은 또렷한 그림자, 1은 연필 결이 가장 선명한 그림자입니다.')
        edit(options,'PencilRoughEdge','경계 거칠기','빛과 그림자가 만나는 자리에 불규칙한 획을 더합니다.')
        edit(options,'PencilTooth','종이 입자','종이의 결을 따라 흑연이 끊어지는 정도입니다.')

        # Keep the pattern presets within reach even in a short window.
        self.pencil_details=W.QPushButton()
        self.pencil_details.setAutoDefault(False)
        self.pencil_details.setCursor(Qt.PointingHandCursor)
        self.pencil_details.setToolTip('연필 결의 방향, 크기와 모서리 설정을 펼치거나 접습니다.')
        self.pencil_details.setObjectName('PencilDetails')
        self.pencil_details.setCheckable(True)
        options.addWidget(self.pencil_details)
        more=W.QWidget()
        detail=layout(True,more)
        options.addWidget(more)
        def expand(on):
            more.setVisible(on)
            self.pencil_details.setText(('▾' if on else '▸')+'   연필 결 · 경계 세부 설정')
        self.pencil_details.toggled.connect(expand)
        expand(False)
        edit(detail,'PencilSpace','연필 좌표','아래의 무늬 좌표와 별개로 연필 결을 투영합니다.',
             ['오브젝트','카메라 축','UV','바닥 XZ'])
        edit(detail,'PencilGrainScale','결 크기','값을 높이면 연필 자국이 커집니다.')
        edit(detail,'PencilBrushAngle','결 각도 (°)','연필 자국의 방향을 회전합니다. 0도는 가로 방향입니다.')
        edit(detail,'PencilEdgeSpread','경계 폭','그림자 가장자리에서 연필 자국이 퍼지는 범위입니다.')
        edit(detail,'PencilEdgeInk','모서리 흑연','볼록한 모서리에 묻는 흑연의 양입니다.')
        h=layout(False,gap=9)
        h.addWidget(label('그림자 빗금과 무늬','sub'))
        h.addWidget(strip(),1)
        options.addLayout(h)

    def pencil_state(self):
        # Reading a pre-1.7 set must not add nodes or change its hatch settings.
        plug=self.node and self.node+'.PencilEnabled'
        enabled=bool(plug and c.objExists(plug) and c.getAttr(plug))
        overlay=self.node and self.node+'.PencilHatch'
        combined=not overlay or not c.objExists(overlay) or bool(c.getAttr(overlay))
        self.pencil_switch.setChecked(enabled)
        self.pencil_hatch.setChecked(combined)
        attr=self.node and self.node+'.PencilUnified'
        unified=bool(attr and c.objExists(attr) and c.getAttr(attr))
        self.pencil_unified.setChecked(unified)
        self.boundary_hint.setText('이 셋의 직접광 그림자를 연필로 대체' if unified else '원본 그림자 위에 연필 추가')
        self.pencil_options.setEnabled(enabled)
        self.pencil_options.setVisible(enabled)
        # Inspection and the shared light mask remain editable in pencil-only mode.
        patterns=not enabled or combined
        for b in self.shadow_presets:
            b.setEnabled(patterns)
        for k,editor in self.inputs.items():
            if (k.startswith('Shadow') and k!='ShadowHatchInspect') or k in ('CastAmount','CastCross','CastNearRange'):
                editor.box.setEnabled(patterns)

    def page_contents(self,i,col):
        def section(txt):
            h=layout(False,gap=9)
            h.addWidget(label(txt,'sub'))
            h.addWidget(strip(),1)
            col.addLayout(h)
        def edit(k,t,data=None,items=None):
            self.inputs[k]=Editor(self,i,col,k,t,data,items)
        def choices(items,fn,prefix=''):
            r=layout(False)
            buttons=[]
            for title,code in items:
                b=button(title,lambda tag=code:fn(tag))
                if prefix:b.setObjectName(prefix+code)
                r.addWidget(b,1)
                buttons.append(b)
            col.addLayout(r)
            return buttons
        if i==0:
            choices([('과슈','Gouache'),('마른 붓','DryBrush'),('수채 번짐','SoftWash')],
                    lambda key:self.perform(m.brush.preset,self.node,key))
            edit('Inspect','미리보기',items=['최종 결과','오브젝트 노멀','붓자국 ID','그라데이션','볼록면과 오목면','마스크'])
            for title,entries in [
                ('붓자국','Amount 강도|BrushSize 붓 크기|Aspect 길이 비율|Rotation 각도|DirectionJitter 방향 변화|Dryness 건조함|Feather 가장자리 번짐|Seed 랜덤 시드'),
                ('색과 표면','ColourJitter 색 변화|Temperature 색온도 변화|NormalPaint 붓결 노멀|NormalRadius 곡면 반지름|PlaneJitter 면 방향 변화|RoughnessPaint 거칠기 변화|MetalPaint 금속성 변화'),
                ('워시와 빛','Wash 워시 강도|WashSpan 범위|WashCentre 중심|WashAngle 기울기|PaintedLight 채색광 강도|SunYaw 방위각|SunHeight 고도각|Edges 모서리 강조|Cavities 틈새 음영')]:
                section(title)
                for item in entries.split('|'):
                    k,t=item.split(' ',1)
                    edit(k,t,m.brush.CONTROLS[k])
            section('색상')
            palette=layout(False,gap=8)
            self.pigment=Combo()
            self.pigment.setMinimumContentsLength(10)
            self.pigment.setSizeAdjustPolicy(W.QComboBox.AdjustToMinimumContentsLengthWithIcon)
            self.pigment.activated.connect(self.swatch)
            self.pigmentbtn=button('기본색',self.edit_base,'셋에서 쓰는 브러시 재질의 기본색')
            self.pigmentbtn.setMinimumWidth(132)
            palette.addWidget(self.pigment,1)
            palette.addWidget(self.pigmentbtn)
            col.addLayout(palette)
            for k,t in [('TopTint','위쪽 워시'),('BottomTint','아래쪽 워시'),('LightTint','채색광'),('EdgeTint','모서리'),('CavityTint','틈새')]:
                edit(k,t)
            section('오브젝트 공간 노멀 맵')
            self.mapbutton=button('노멀 맵 선택',self.map_file)
            col.addWidget(button('선택한 메시의 노멀 EXR 굽기',self.bake,
                                 'UV가 있는 셋의 메시 하나를 선택하세요. 1024 × 1024 EXR로 저장합니다.'))
            col.addWidget(self.mapbutton)
            edit('MapMix','맵 반영',m.brush.CONTROLS['MapMix'])
            return
        shadow=i==2
        pre='Shadow' if shadow else ''
        r=layout(False,gap=8)
        t=label('디렉셔널 라이트')
        t.setFixedWidth(116)
        r.addWidget(t)
        light=Combo()
        light.setMinimumContentsLength(8)
        light.setSizeAdjustPolicy(W.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        light.setToolTip('같은 셋의 Hatch, Hatch Shadow, Highlight가 함께 사용하는 빛')
        light.activated.connect(lambda idx:self.set_light(light.itemData(idx)))
        self.lights.append(light)
        r.addWidget(light,1)
        r.addWidget(button('선택',self.select_light))
        col.addLayout(r)
        if i==3:
            choices([('망점','Dots'),('빗금','Hatch'),('반짝임','Glints'),('망점 + 반짝임','Both')],
                    lambda key:self.perform(_high_preset,self.node,key),'High')
            edit('HighPattern','패턴 모양',items=m.graph.PATTERNS)
            edit('HighInspect','미리보기',items=['최종 결과','빛 마스크','무늬와 반짝임'])
            edit('HighColor','하이라이트 색')
            def slider(key,title,hint):
                edit(key,title,m.graph.HIGHLIGHT[key])
                editor=self.inputs[key]
                editor.input.setToolTip(hint)
                editor.bar.setToolTip(hint)
            slider('HighAmount','무늬 강도','패턴의 진하기입니다. 0으로 설정하면 반짝임만 남습니다.')
            slider('HighSpark','반짝임 강도','선택한 패턴 위에 빛의 반사에 따른 반짝임을 더합니다.')
            section('빛을 받는 범위')
            slider('HighThreshold','시작 밝기','값을 높이면 밝은 곳에만 무늬가 나타납니다.')
            slider('HighFeather','경계 부드러움','빛이 약해질 때 무늬가 작아지는 구간의 폭입니다.')
            slider('HighRim','가장자리 강조','카메라에서 비스듬히 보이는 면을 강조합니다.')
            slider('HighNormal','붓결 노멀 반영','붓결의 굴곡이 빛을 받는 정도를 조절합니다.')
            section('무늬 크기와 방향')
            edit('HighSpace','무늬 좌표',items=['화면 픽셀','오브젝트','UV'])
            slider('HighSpacing','격자 간격 (px)','최종 렌더의 픽셀 단위로 무늬 간격을 정합니다.')
            slider('HighUnit','격자 간격','오브젝트 좌표 또는 UV 좌표에서의 간격입니다.')
            slider('HighSize','무늬 크기','격자 간격에 비례해 도형의 크기나 빗금의 굵기를 조절합니다.')
            slider('HighSides','윗면 무늬 억제','Y축 기준 위아래를 향하는 면에서 무늬만 줄입니다. 반짝임은 유지됩니다.')
            slider('HighAngle','무늬 각도 (°)','격자를 회전해 무늬의 기울기를 바꿉니다.')
            section('반짝임')
            slider('HighFocus','반사 초점','값을 높이면 반짝이는 영역이 좁아집니다.')
            slider('HighPitch','별 간격 (배)','격자 간격의 몇 배마다 별빛을 배치할지 정합니다.')
            slider('HighLength','별 크기','별빛이 뻗는 길이를 조절합니다.')
            slider('HighHalo','빛 번짐','별빛 주변의 부드러운 광채를 조절합니다.')
            return
        group=pre or 'Hatch'
        if shadow:
            self.pencil_controls(i,col)
        presets=choices([('평행선','Parallel'),('교차선','Cross'),('진한 펜','Pen'),('망점','Dots')],
                        lambda name:self.perform(_preset,self.node,pre,name),group)
        if shadow:
            self.shadow_presets=presets
        edit(group+'Pattern','패턴 모양',items=m.graph.PATTERNS)
        edit(pre+'HatchInspect','미리보기',items=['최종 결과','흰 종이','빛 반응']+(['가림 범위','접촉 범위'] if shadow else []))
        edit(pre+'HatchSpace','무늬 좌표',items=['오브젝트','카메라 축','UV','바닥 XZ'])
        edit(pre+'InkColor','잉크 색')
        if shadow:
            section('드리운 그림자')
            for k,t in [('CastAmount','그림자 무늬'),('CastCross','접촉부 교차선'),('CastNearRange','접촉 범위')]:
                edit(k,t,m.hatch.shadow_controls[k])
            edit('CastEdge','그림자 경계',items=['라이트 각도 연동','수동'])
            edit('CastSpread','경계 퍼짐',m.hatch.shadow_controls['CastSpread'])
            edit('CastDistance','최대 추적 거리',m.hatch.shadow_controls['CastDistance'])
        else:
            self.outline_controls(i,col)
        section('무늬 크기와 방향')
        edit('ShadowUnit' if shadow else 'HatchUnit','기준 크기',(.15,.0001,1e5))
        for k,t in [('HatchAmount','잉크 강도'),('HatchSpacing','무늬 간격'),('HatchWidth','크기 / 선 굵기'),
                    ('HatchAngle','무늬 각도 (°)'),('CrossAngle','교차 각도 (°)'),('CrossAmount','교차 농도'),('HatchWobble','손 떨림')]:
            edit(pre+k,t,m.hatch.controls[k])
        if not shadow:
            section('표면 음영')
            for k,t in [('FollowNormal','붓결 노멀 반영'),('HatchStart','무늬 시작 명암'),
                        ('CrossStart','교차 시작 명암'),('HatchSoftness','명암 번짐')]:
                edit(k,t,m.hatch.controls[k])

    def error(self,exc):
        text=str(exc)
        self.status.setText(text)
        self.status.setStyleSheet('color:#ffb396;')
        c.warning('Brush Studio Sets | '+text)

    def buttons(self):
        if self.busy or self.closing:return
        row=self.setlist.currentRow()
        active=bool(self.node)
        self.minus.setEnabled(active)
        self.up.setEnabled(active and row>0)
        self.down.setEnabled(active and row<len(self.names)-1)
        self.addbtn.setEnabled(active)
        self.subbtn.setEnabled(bool(self.meshlist.selectedItems()))
        self.pickbtn.setEnabled(bool(self.meshlist.count()))

    def queue(self,*_):
        if not self.closing and not self.sliding:
            self.timer.start(40)

    def _notify_manager(self):
        if callable(self._on_sync):
            try:
                self._on_sync()
            except Exception:
                pass

    def select_studio(self,studio):
        self.studio=studio
        self.studio_uuid=(c.ls(studio,uuid=True)[0] if (studio and not m.is_virtual_studio(studio) and c.objExists(studio)) else None)
        self.setname=None
        self.node=None
        self.refresh()

    def _resolve_studio(self):
        if self.studio is None:
            return None
        if m.is_virtual_studio(self.studio):
            return self.studio if self.studio in m.studios() else None
        if c.objExists(self.studio):
            return self.studio
        if self.studio_uuid:
            for st in m.studios():
                if not m.is_virtual_studio(st) and (c.ls(st,uuid=True) or [None])[0]==self.studio_uuid:
                    self.studio=st
                    return st
        return None

    def refresh(self,preferred=None):
        if self.closing or self.busy or self.sliding:return
        self.timer.stop()
        if self.studio is not None:
            resolved=self._resolve_studio()
            if resolved is None:
                self._hide_or_close()
                return
            st_title=m.studio_title(resolved)
            self.studio_badge.setText(st_title)
            self.studio_badge.show()
            title_txt='Brush Studio  •  '+st_title
            self.setWindowTitle(title_txt)
            try:
                if c.workspaceControl(INSPECTOR_WORKSPACE,q=True,exists=True):
                    c.workspaceControl(INSPECTOR_WORKSPACE,e=True,label=title_txt)
            except Exception:
                pass
        else:
            self.studio_badge.hide()
            self.setWindowTitle('Brush Studio  •  Sets')
        self.busy=True
        try:
            names=m.sets(self.studio)
            selected=preferred or self.setname
            row=names.index(selected) if selected in names else min(len(names)-1,max(0,self.setlist.currentRow()))
            self.names=names
            self.setlist.clear()
            self.setcount.setText(str(len(names)))
            for s in names:
                item=W.QListWidgetItem(m.title(s))
                item.setToolTip(s)
                self.setlist.addItem(item)
            self.setlist.setCurrentRow(row)
        finally:
            self.busy=False
        self.pick(row)

    def pick(self,row):
        if self.busy or self.closing:return
        self.busy=True
        try:
            self.setname=self.names[row] if 0<=row<len(self.names) else None
            self.node=m.ctrl(self.setname) if self.setname else None
            self.report_key=c.ls(self.node,uuid=True)[0] if self.node else None
            self.show_failures()
            self.meshlist.clear()
            self.paths=m.members(self.setname) if self.node else []
            self.meshcount.setText(str(len(self.paths)))
            parents=[p.rsplit('|',1)[0] for p in self.paths]
            names=[p.split('|')[-1] for p in parents]
            for path,parent,name in zip(self.paths,parents,names):
                text=name if names.count(name)==1 else (path if parents.count(parent)>1 else parent)
                item=W.QListWidgetItem(text)
                item.setData(Qt.UserRole,path)
                item.setToolTip(path)
                self.meshlist.addItem(item)
            for i,switch in enumerate(self.switches):
                switch.setEnabled(bool(self.node))
                plug=self.node and self.node+'.'+m.FLAGS[i]
                switch.setChecked(bool(plug and c.objExists(plug) and c.getAttr(plug)))
            self.pencil_state()
            if self.node:
                self.read()
            if self.node and not self.switches[self.page].isChecked():
                self.page=next((i for i,w in enumerate(self.switches) if w.isChecked()),self.page)
            self.tab(self.page)
        except Exception as exc:
            self.error(exc)
        finally:
            self.busy=False
        self.buttons()

    def highlight_space(self,space):
        self.inputs['HighSpacing'].box.setVisible(space==0)
        self.inputs['HighUnit'].box.setVisible(space!=0)

    def read(self):
        if not self.node:return
        # Both new and legacy sets acquire these plugs only on first activation.
        # Show disabled defaults when changing sets or undoing that first click.
        for key,editor in self.inputs.items():
            plug=self.node+'.'+key
            if key in PATTERN_KEYS and not c.objExists(plug):
                # A legacy shader draws cross-hatching whenever it has a second pass.
                if key=='HighPattern':
                    val=0
                else:
                    amount='ShadowCrossAmount' if key=='ShadowPattern' else 'CrossAmount'
                    val=2 if c.getAttr(self.node+'.'+amount)>0 else 1
            elif key.startswith('High') and not c.objExists(plug):
                val=m.graph.HIGHLIGHT[key][0] if key in m.graph.HIGHLIGHT else (
                    [(1.,.952,.87)] if key=='HighColor' else 0)
            elif key.startswith('Outline') and not c.objExists(plug):
                val=m.outline.CONTROLS[key][0] if key in m.outline.CONTROLS else (
                    [(.012,.009,.021)] if key=='OutlineColor' else int(key=='OutlinePasses'))
            elif key.startswith('Pencil') and not c.objExists(plug):
                val=m.graph.PENCIL[key][0] if key in m.graph.PENCIL else (
                    [m.graph.PENCIL_COLOR] if key=='PencilColor' else 0)
            else:
                val=c.getAttr(plug)
            editor.update(val)
        self.highlight_space(self.inputs['HighSpace'].input.currentIndex())
        self.inputs['CastSpread'].box.setEnabled(bool(c.getAttr(self.node+'.CastEdge')))
        linked=m.graph.current(self.node)
        options=m.lights()
        for combo in self.lights:
            with Q.QSignalBlocker(combo):
                combo.clear()
                combo.addItem('현재 방향 고정',None)
                for path in options:
                    combo.addItem(path.lstrip('|'),path)
                combo.setCurrentIndex(options.index(linked)+1 if linked in options else 0)
        with Q.QSignalBlocker(self.pigment):
            previous=self.pigment.currentData()
            self.pigment.clear()
            for mat,plug in m.pigments(self.setname):
                self.pigment.addItem(mat,plug)
            index=self.pigment.findData(previous) if previous else -1
            if index>=0:self.pigment.setCurrentIndex(index)
        self.swatch()
        tex=m.graph._lookup(self.node,'NormalMap')
        path=c.getAttr(tex+'.filename') if tex else ''
        self.mapbutton.setText('노멀 맵 교체   ·   '+Path(path).name if path else '노멀 맵 선택')
        self.mapbutton.setToolTip(path)

    def tab(self,i):
        self.page=i
        self.stack.setCurrentIndex(i)
        for j,(frame,b) in enumerate(self.tabs):
            active=(j==i)
            bg='#3b3e44' if active else '#313338'
            edge=ACCENT[j] if active else '#474b50'
            frame.setStyleSheet('QFrame#tab%d {background:%s;border-bottom:2px solid %s;}'%(j,bg,edge))
            b.setStyleSheet('QPushButton{border:none;padding:0 2px;background:transparent;text-align:left;font-weight:600;color:%s;} QPushButton:hover{color:white;}'%(edge if active else '#c0c5cd'))
            self.stack.widget(j).widget().setEnabled(self.switches[j].isChecked())
        self.status.setStyleSheet('')
        if not self.node:
            msg='왼쪽 + 로 셋을 만들거나 기존 효과를 가져오세요.'
        elif not self.paths:
            msg='Maya에서 메시를 고른 뒤 오른쪽 + 선택 추가를 누르세요.'
        elif not self.switches[i].isChecked():
            msg=PAGES[i]+' 탭의 스위치를 켜면 아래 설정을 편집할 수 있습니다.'
        else:
            on=[title for title,w in zip(PAGES,self.switches) if w.isChecked()]
            msg=m.title(self.setname)+'    /    '+'   +   '.join(on)
        self.status.setText(msg)

    def toggle(self,i,on):
        if not self.node or self.busy:return
        if on:
            m.clear_set_disabled(self.node)
            if self.studio is not None:
                m.clear_studio_disabled(self.studio)
        if m.FLAGS[i]=='HighlightEnabled':
            self.page=i
            self.perform(m.enable_highlight,self.setname,on)
            # Keep this tab open after switching off, but leave error messages intact.
            if self.switches[i].isChecked()==on:self.tab(i)
            self._notify_manager()
            return
        self.value(m.FLAGS[i],on)
        self.switches[i].setChecked(bool(c.getAttr(self.node+'.'+m.FLAGS[i])))
        self.tab(i)
        self._notify_manager()

    def value(self,k,val):
        if self.busy or not self.node or self.closing:return
        if k in PATTERN_KEYS:
            self.perform(m.pattern,self.node,k,int(val))
            return
        try:
            c.setAttr(self.node+'.'+k,int(val) if k=='OutlineSeed' else val)
            if k=='CastEdge':self.inputs['CastSpread'].box.setEnabled(bool(val))
            if k=='HighSpace':self.highlight_space(val)
            if k=='PencilHatch':self.pencil_state()
        except Exception as exc:
            self.error(exc)
            self.queue()

    def start_slide(self):
        if not self.sliding and c.undoInfo(q=True,state=True):
            c.undoInfo(openChunk=True,chunkName='Brush Studio slider')
            self.sliding=True

    def stop_slide(self):
        if self.sliding:
            self.sliding=False
            c.undoInfo(closeChunk=True)


    def swatch(self,*_):
        plug=self.pigment.currentData()
        available=bool(plug and c.objExists(plug))
        editable=available and c.getAttr(plug,settable=True) and not c.connectionInfo(plug,isDestination=True)
        self.pigmentbtn.setEnabled(editable)
        if editable:
            rgb=[max(0,min(255,round(max(0,x)**(1/2.2)*255))) for x in c.getAttr(plug)[0]]
            color='#222' if sum(rgb)>415 else '#fff'
            self.pigmentbtn.setText('기본색 편집')
            self.pigmentbtn.setStyleSheet('QPushButton{background:rgb(%d,%d,%d);color:%s;} QPushButton:disabled{color:#858891;background:#35373c;}'%(*rgb,color))
        else:
            self.pigmentbtn.setStyleSheet('')
            self.pigmentbtn.setText('기존 연결 유지' if available else '재질 없음')

    def edit_base(self):
        plug=self.pigment.currentData()
        c.colorEditor(rgbValue=tuple(c.getAttr(plug)[0]))
        if c.colorEditor(q=True,result=True):
            self.perform(_color,plug,c.colorEditor(q=True,rgbValue=True))

    def bake(self):
        meshes=self.selected() or [p for p in m.selection() if p in self.paths]
        if len(meshes)!=1:
            self.error('오른쪽 목록에서 UV가 있는 메시 하나를 선택하세요.')
            return
        dirs=c.fileDialog2(caption='EXR을 저장할 상위 폴더',fileMode=3)
        if dirs:
            path=self.perform(m.bake,self.setname,meshes[0],dirs[0])
            if path:
                W.QMessageBox.information(self,'Brush Studio','노멀 EXR을 저장했습니다.\n'+str(path))

    def color(self,key):
        rgb=c.getAttr(self.node+'.'+key)[0]
        c.colorEditor(rgbValue=tuple(rgb))
        if c.colorEditor(q=True,result=True):
            v=c.colorEditor(q=True,rgbValue=True)
            self.perform(_color,self.node+'.'+key,v)

    def set_light(self,light):
        if light:self.perform(m.graph.bind,self.node,light)
        else:self.perform(m.graph.freeze,self.node)

    def select_light(self):
        linked=m.graph.current(self.node)
        if linked:c.select(linked,r=True)
        else:self.error('먼저 연결할 디렉셔널 라이트를 선택하세요.')

    def map_file(self):
        paths=c.fileDialog2(caption='오브젝트 공간 노멀 맵',fileMode=1,
                            fileFilter='Images (*.png *.tif *.tiff *.exr *.tx *.tga)')
        if paths:self.perform(m.graph.object_map,self.node,paths[0])

    def perform(self,fn,*args):
        if self.busy or self.closing:return
        self.stop_slide()
        self.busy=True
        try:
            result=m.edit(fn,*args)
        except Exception as exc:
            self.busy=False
            self.refresh()
            self.error(exc)
            return
        finally:
            self.busy=False
        if fn==m.add_partial:
            self.record_failures(result)
            preferred=result['set']
        elif fn==m.convert:preferred=result[0]
        elif fn in (m.create,m.rename,m.move,m.add,m.remove):preferred=result
        else:preferred=self.setname
        self.refresh(preferred)
        self._notify_manager()
        if fn==m.add_partial:
            self.status.setText('추가 %d개    ·    이미 등록 %d개    ·    실패 %d개'%(
                len(result['added']),len(result['skipped']),len(result['failed'])))
        return result

    def new_set(self):
        name,ok=W.QInputDialog.getText(self,'셋 추가','새 셋 이름',text=m.unique('main_set',studio=self.studio))
        if ok:self.perform(m.create,name,None,self.studio)

    def rename_set(self):
        if not self.setname:return
        name,ok=W.QInputDialog.getText(self,'이름 변경','셋 이름',text=m.title(self.setname))
        if ok:self.perform(m.rename,self.setname,name,self.studio)

    def shift(self,step):
        self.perform(m.move,self.setname,step,self.studio)

    def confirm(self,text,ok):
        d=W.QMessageBox(self)
        d.setWindowTitle('Brush Studio')
        d.setText(text)
        yes=d.addButton(ok,W.QMessageBox.AcceptRole)
        no=d.addButton('취소',W.QMessageBox.RejectRole)
        d.setDefaultButton(no)
        d.exec()
        return d.clickedButton()==yes

    def erase(self):
        if self.setname and (not self.paths or self.confirm(
                m.title(self.setname)+' 셋을 삭제하고 메시의 이전 재질을 복원할까요?', '셋 삭제')):
            self.perform(m.delete,self.setname)

    def add_mesh(self):
        paths=m.selection()
        if not paths:
            self.error('Maya에서 추가할 메시 또는 그룹을 선택하세요.')
            return
        self.add_paths(paths)

    def add_paths(self,paths):
        overlap=m.clashes(self.setname,paths)
        if overlap:
            message=' · '.join(m.title(n) for n in overlap)+'에 있는 메시를 현재 셋으로 이동할까요?'
            if not self.confirm(message,'이동'):return
        self.perform(m.add_partial,self.setname,paths,True)

    def selected(self):
        return [a.data(Qt.UserRole) for a in self.meshlist.selectedItems()]

    def remove_mesh(self):
        self.perform(m.remove,self.setname,self.selected())

    def select_mesh(self):
        shapes=self.selected() or self.paths
        if shapes:
            try:c.select(list(dict.fromkeys(p.rsplit('|',1)[0] for p in shapes)),replace=True)
            except Exception as exc:
                self.refresh()
                self.error(exc)

    def convert(self):
        if self.confirm('기존 브러시와 빗금이 적용된 메시를 설정별로 묶을까요?\n셋에서 제외하면 이전 재질로 돌아갑니다.','가져오기'):
            self.perform(m.convert,self.studio)

    def closeEvent(self,event):
        self.closing=True
        self.stop_slide()
        self._remove_listeners()
        event.accept()


def _color(plug,rgb):
    c.setAttr(plug,*rgb,type='float3')


def _high_preset(node,name):
    # Upgrade older shader graphs and apply the preset within a single undo.
    m.pattern(node,'HighPattern',1 if name=='Hatch' else 0)
    m.graph.high_preset(node,name)


def _preset(node,pre,name):
    pattern,cross,width={'Parallel':(1,0,.18),'Cross':(2,.9,.22),
                         'Pen':(2,1,.31),'Dots':(0,0,.32)}[name]
    m.pattern(node,(pre or 'Hatch')+'Pattern',pattern)
    for key,val in [('CrossAmount',cross),('HatchWidth',width),('HatchAmount',.97)]:
        c.setAttr(node+'.'+pre+key,val)


class BrushListWindow(W.QWidget):
    """Window 1: dockable top-level Brush Studio manager (Pencil+ 4 Line style, reference-friendly).
    Each entry is a Brush Studio container; selecting one opens Window 2 (full Brush Studio 1.8)."""

    def __init__(self,parent=None):
        super().__init__(parent)
        self.setObjectName(LIST_NAME)
        self.setWindowTitle('Brush Studio')
        self.setWindowIcon(_brush_icon())
        self.setAttribute(Qt.WA_StyledBackground,True)
        self.setSizePolicy(W.QSizePolicy.Expanding,W.QSizePolicy.Expanding)
        self.setMinimumWidth(0)
        self.setStyleSheet(CSS)
        self.busy=True
        self.closing=False
        self.studios=[]
        self.jobs=[]
        self.undo_events=[]
        self._checkbox_toggled_at=0.0
        self.timer=Q.QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.refresh)

        body=layout(True,self,8,10)
        head=layout(False,gap=8)
        head.addWidget(Mark())
        head.addWidget(label('Brush Studio','listbrand'))
        head.addStretch()
        self.count_lbl=label('0','count')
        head.addWidget(self.count_lbl)
        body.addLayout(head)

        mid=layout(False,gap=4)
        self.setlist=W.QListWidget()
        self.setlist.setObjectName('BrushMasterList')
        self.setlist.setSelectionMode(W.QAbstractItemView.SingleSelection)
        self.setlist.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setlist.setTextElideMode(Qt.ElideMiddle)
        self.setlist.setToolTip('클릭하여 Brush Studio 설정 창 열기 · 더블클릭하여 이름 변경')
        self.setlist.itemClicked.connect(self._on_item_clicked)
        self.setlist.itemDoubleClicked.connect(lambda *_:self.rename_studio())
        self.setlist.itemChanged.connect(self._on_item_changed)
        self.setlist.itemSelectionChanged.connect(self._update_buttons)
        mid.addWidget(self.setlist,1)

        arrows=layout(True,gap=4)
        arrows.addStretch()
        self.up_btn=button('↑',lambda:self.shift(-1),'위로 이동',24)
        self.down_btn=button('↓',lambda:self.shift(1),'아래로 이동',24)
        for b in (self.up_btn,self.down_btn):
            b.setObjectName('arrow')
            arrows.addWidget(b)
        arrows.addStretch()
        mid.addLayout(arrows)
        body.addLayout(mid,1)

        actions=layout(False,gap=6)
        self.add_btn=button('Add',self.new_studio,'새 Brush Studio 추가')
        self.del_btn=button('Delete',self.erase_studio,'선택된 Brush Studio 삭제 및 기존 재질 복원')
        self.ref_btn=button('↻',self.refresh,'씬의 Brush Studio 목록 새로고침',36)
        actions.addWidget(self.add_btn,1)
        actions.addWidget(self.del_btn,1)
        actions.addWidget(self.ref_btn)
        body.addLayout(actions)

        self.status=label('브러쉬 스튜디오를 선택하면 상세 설정 창이 열립니다.','tip')
        self.status.setWordWrap(True)
        body.addWidget(self.status)

        self.busy=False
        self.refresh(preserve_selection=False)
        self.add_btn.setFocus()
        self._install_listeners()

    def _install_listeners(self):
        if not self.undo_events:
            self.undo_events=[om.MEventMessage.addEventCallback(event,self.queue) for event in ('Undo','Redo')]
        if not self.jobs:
            for event in ('SceneOpened','NewSceneOpened','PostSceneRead','NameChanged'):
                if event in (c.scriptJob(listEvents=True) or []):
                    callback=self.new_scene if event in ('SceneOpened','NewSceneOpened') else self.queue
                    self.jobs.append(c.scriptJob(event=(event,callback)))

    def _remove_listeners(self):
        self.timer.stop()
        for j in self.jobs:
            try:
                if c.scriptJob(exists=j):
                    c.scriptJob(kill=j,force=True)
            except Exception:
                pass
        self.jobs.clear()
        for callback in self.undo_events:
            try:
                om.MMessage.removeCallback(callback)
            except Exception:
                pass
        self.undo_events.clear()

    def showEvent(self,event):
        super().showEvent(event)
        self.closing=False
        self._install_listeners()

    def _current_studio(self):
        row=self.setlist.currentRow()
        return self.studios[row] if 0<=row<len(self.studios) else None

    def _update_buttons(self):
        if self.busy or self.closing:return
        row=self.setlist.currentRow()
        has=0<=row<len(self.studios)
        st=self.studios[row] if has else None
        is_real=has and not m.is_virtual_studio(st)
        self.del_btn.setEnabled(has)
        self.up_btn.setEnabled(is_real and row>0)
        self.down_btn.setEnabled(is_real and row<len(self.studios)-1 and not m.is_virtual_studio(self.studios[row+1]))

    def queue(self,*_):
        if not self.closing:
            self.timer.start(40)

    def new_scene(self,*_):
        self.refresh(preserve_selection=False)

    def refresh(self,preferred=None,preserve_selection=True):
        if self.closing or self.busy:return
        self.timer.stop()
        self.busy=True
        try:
            prev=preferred if preferred is not None else (self._current_studio() if preserve_selection else None)
            items=m.studios()
            self.studios=items
            self.count_lbl.setText(str(len(items)))
            with Q.QSignalBlocker(self.setlist):
                self.setlist.clear()
                for st in items:
                    item=W.QListWidgetItem(m.studio_title(st))
                    item.setFlags(item.flags()|Qt.ItemIsUserCheckable)
                    item.setCheckState(Qt.Checked if m.is_studio_enabled(st) else Qt.Unchecked)
                    item.setData(Qt.UserRole,st)
                    item.setToolTip(str(st))
                    self.setlist.addItem(item)
                if prev in items:
                    self.setlist.setCurrentRow(items.index(prev))
                else:
                    self.setlist.setCurrentRow(-1)
                    self.setlist.clearSelection()
        finally:
            self.busy=False
        self._update_buttons()
        insp=_find_inspector()
        if insp is not None and not insp.closing and insp.isVisible():
            insp.queue()

    def _on_item_changed(self,item):
        if self.busy or self.closing:return
        studio=item.data(Qt.UserRole)
        if studio is None:
            return
        want=item.checkState()==Qt.Checked
        cur=m.is_studio_enabled(studio)
        if want==cur:
            return
        import time
        self._checkbox_toggled_at=time.monotonic()
        try:
            m.edit(m.set_studio_enabled,studio,want)
            self.status.setStyleSheet('')
            self.status.setText(m.studio_title(studio)+(' 활성화' if want else ' 비활성화'))
        except Exception as exc:
            self.error(exc)
            self.refresh(studio)
            return
        insp=_find_inspector()
        if insp is not None and not insp.closing and insp.isVisible() and insp.studio==studio:
            insp.refresh()

    def _on_item_clicked(self,item):
        if self.busy or self.closing:return
        import time
        # Clicking only the checkbox toggles active state without popping Window 2
        if time.monotonic()-self._checkbox_toggled_at<0.15:
            return
        studio=item.data(Qt.UserRole)
        if studio is not None:
            show_inspector(studio,anchor=self)

    def error(self,exc):
        text=str(exc)
        self.status.setText(text)
        self.status.setStyleSheet('color:#ffb396;')
        c.warning('Brush Studio | '+text)

    def confirm(self,text,ok):
        d=W.QMessageBox(self)
        d.setWindowTitle('Brush Studio')
        d.setText(text)
        yes=d.addButton(ok,W.QMessageBox.AcceptRole)
        no=d.addButton('취소',W.QMessageBox.RejectRole)
        d.setDefaultButton(no)
        d.exec()
        return d.clickedButton()==yes

    def new_studio(self):
        try:
            created=m.edit(m.create_studio,m.unique_studio('brushstudio'))
        except Exception as exc:
            self.error(exc)
            return
        self.refresh(created)
        show_inspector(created,anchor=self)

    def rename_studio(self):
        studio=self._current_studio()
        if studio is None or m.is_virtual_studio(studio):return
        name,ok=W.QInputDialog.getText(self,'이름 변경','Brush Studio 이름',text=m.studio_title(studio))
        if ok:
            try:
                renamed=m.edit(m.rename_studio,studio,name)
            except Exception as exc:
                self.error(exc)
                return
            self.refresh(renamed)
            insp=_find_inspector()
            if insp is not None and not insp.closing and insp.isVisible() and insp.studio==studio:
                insp.select_studio(renamed)

    def shift(self,step):
        studio=self._current_studio()
        if studio is None or m.is_virtual_studio(studio):return
        try:
            moved=m.edit(m.move_studio,studio,step)
        except Exception as exc:
            self.error(exc)
            return
        self.refresh(moved)

    def erase_studio(self):
        studio=self._current_studio()
        if studio is None:return
        owned_sets=m.sets(studio)
        if not owned_sets or self.confirm(
                m.studio_title(studio)+' 와(과) 포함된 셋 %d개를 삭제하고 기존 재질을 복원할까요?'%len(owned_sets),'삭제'):
            try:
                m.edit(m.delete_studio,studio)
            except Exception as exc:
                self.error(exc)
                return
            insp=_find_inspector()
            if insp is not None and not insp.closing and insp.studio==studio:
                insp._hide_or_close()
            self.refresh(preserve_selection=False)

    def closeEvent(self,event):
        self.closing=True
        self._remove_listeners()
        event.accept()


def _is_valid(w):
    return w is not None and shiboken6.isValid(w)


def _maya_parent():
    return shiboken6.wrapInstance(int(MQtUtil.mainWindow()),W.QWidget)


def _workspace_widget(ctrl_name):
    try:
        ptr=MQtUtil.findControl(ctrl_name)
        if ptr is not None:
            return shiboken6.wrapInstance(int(ptr),W.QWidget)
    except Exception:
        pass
    return None


def _find_list():
    if _is_valid(_list_widget_ref):
        return _list_widget_ref
    return None


def _find_inspector():
    if _is_valid(_inspector_widget_ref):
        return _inspector_widget_ref
    return None


def _clear_host(host):
    lay=host.layout()
    if lay is None:
        lay=W.QVBoxLayout(host)
    lay.setContentsMargins(0,0,0,0)
    lay.setSpacing(0)
    while lay.count():
        it=lay.takeAt(0)
        ch=it.widget()
        if ch is not None:
            try:
                if hasattr(ch,'_remove_listeners'):
                    ch._remove_listeners()
                ch.setParent(None)
                ch.deleteLater()
            except Exception:
                pass
    return lay


def _attach_list_workspace():
    global _list_widget_ref
    host=_workspace_widget(LIST_WORKSPACE)
    if host is None:
        return None
    if _is_valid(_list_widget_ref) and _list_widget_ref.parent() is host:
        _list_widget_ref.closing=False
        _list_widget_ref._install_listeners()
        return _list_widget_ref
    lay=_clear_host(host)
    widget=BrushListWindow(parent=host)
    lay.addWidget(widget)
    _list_widget_ref=widget
    def _on_dead(_obj=None,w=widget):
        global _list_widget_ref
        try:
            w._remove_listeners()
        except Exception:
            pass
        if _list_widget_ref is w:
            _list_widget_ref=None
    widget.destroyed.connect(_on_dead)
    return widget


def _attach_inspector_workspace(studio=None):
    global _inspector_widget_ref
    host=_workspace_widget(INSPECTOR_WORKSPACE)
    if host is None:
        return None
    def _sync_list():
        lw=_find_list()
        if lw is not None and not lw.closing:
            lw.queue()
    if _is_valid(_inspector_widget_ref) and _inspector_widget_ref.parent() is host:
        _inspector_widget_ref.closing=False
        _inspector_widget_ref._install_listeners()
        if studio is not None:
            _inspector_widget_ref.select_studio(studio)
        return _inspector_widget_ref
    lay=_clear_host(host)
    widget=SetsWindow(parent=host,studio=studio,on_sync=_sync_list)
    lay.addWidget(widget)
    _inspector_widget_ref=widget
    def _on_dead(_obj=None,w=widget):
        global _inspector_widget_ref
        try:
            w._remove_listeners()
        except Exception:
            pass
        if _inspector_widget_ref is w:
            _inspector_widget_ref=None
    widget.destroyed.connect(_on_dead)
    return widget


def _restore_list_workspace():
    _attach_list_workspace()


def _restore_inspector_workspace():
    global _pending_inspector_studio
    target=_pending_inspector_studio
    _pending_inspector_studio=None
    if target is None:
        sts=m.studios()
        target=sts[0] if sts else None
    _attach_inspector_workspace(target)


def _on_list_closed():
    if _is_valid(_list_widget_ref):
        try:
            _list_widget_ref._remove_listeners()
        except Exception:
            pass
    try:
        from reatoon import post_process
        post_process._schedule_viewport_repaint()
    except Exception:
        pass


def _on_inspector_closed():
    if _is_valid(_inspector_widget_ref):
        try:
            _inspector_widget_ref._remove_listeners()
        except Exception:
            pass
    try:
        from reatoon import post_process
        post_process._schedule_viewport_repaint()
    except Exception:
        pass


def show_list(raise_only=False):
    """Open dockable Window 1 (Brush Studio Container List). Does NOT auto-open Window 2."""
    global _list_widget_ref
    try:
        ui_script='import reatoon.brush_studio as _rpbs; _rpbs._restore_list_workspace()'
        close_cmd='import reatoon.brush_studio as _rpbs; _rpbs._on_list_closed()'
        vis_cmd='import reatoon.brush_studio as _rpbs; _rpbs._on_visibility_changed()'
        prev_parent=None
        try:
            prev_parent=c.setParent(query=True)
        except Exception:
            prev_parent=None
        try:
            if c.workspaceControl(LIST_WORKSPACE,query=True,exists=True):
                widget=_attach_list_workspace()
                c.workspaceControl(
                    LIST_WORKSPACE,edit=True,label='Brush Studio',
                    minimumWidth=240,widthProperty='preferred',heightProperty='free',
                    uiScript=ui_script,closeCommand=close_cmd,visibleChangeCommand=vis_cmd,
                    visible=True,restore=True,
                )
                if widget is not None:
                    widget.refresh(preserve_selection=raise_only)
                    if not raise_only:
                        widget.add_btn.setFocus()
                    return widget
            else:
                c.workspaceControl(
                    LIST_WORKSPACE,label='Brush Studio',retain=True,floating=True,
                    initialWidth=330,initialHeight=390,minimumWidth=240,
                    widthProperty='preferred',heightProperty='free',
                    uiScript=ui_script,closeCommand=close_cmd,visibleChangeCommand=vis_cmd,
                )
                widget=_attach_list_workspace()
                if widget is not None:
                    return widget
        finally:
            if prev_parent:
                try:
                    c.setParent(prev_parent)
                except Exception:
                    pass
    except Exception:
        pass

    # Fallback standalone window
    if _is_valid(_list_widget_ref):
        _list_widget_ref.show()
        _list_widget_ref.raise_()
        _list_widget_ref.activateWindow()
        if not raise_only:
            _list_widget_ref.refresh(preserve_selection=False)
        return _list_widget_ref
    win=BrushListWindow(_maya_parent())
    win.setWindowFlags(win.windowFlags()|Qt.Window)
    win.resize(330,390)
    _list_widget_ref=win
    win.show()
    win.raise_()
    return win


def show_inspector(studio,anchor=None):
    """Open or update dockable Window 2 (full Brush Studio 1.8 Sets + Meshes) for the chosen studio."""
    global _inspector_widget_ref
    if studio is None:
        return None
    if not m.is_virtual_studio(studio) and not c.objExists(studio):
        return None
    title_txt='Brush Studio  •  '+m.studio_title(studio)
    try:
        ui_script='import reatoon.brush_studio as _rpbs; _rpbs._restore_inspector_workspace()'
        close_cmd='import reatoon.brush_studio as _rpbs; _rpbs._on_inspector_closed()'
        vis_cmd='import reatoon.brush_studio as _rpbs; _rpbs._on_visibility_changed()'
        prev_parent=None
        try:
            prev_parent=c.setParent(query=True)
        except Exception:
            prev_parent=None
        try:
            existed=bool(c.workspaceControl(INSPECTOR_WORKSPACE,query=True,exists=True))
            if existed:
                widget=_attach_inspector_workspace(studio)
                c.workspaceControl(
                    INSPECTOR_WORKSPACE,edit=True,label=title_txt,
                    minimumWidth=320,widthProperty='preferred',heightProperty='free',
                    uiScript=ui_script,closeCommand=close_cmd,visibleChangeCommand=vis_cmd,
                    visible=True,restore=True,
                )
                if widget is not None:
                    return widget
            else:
                global _pending_inspector_studio
                _pending_inspector_studio=studio
                try:
                    c.workspaceControl(
                        INSPECTOR_WORKSPACE,label=title_txt,retain=True,floating=True,
                        initialWidth=566,initialHeight=760,minimumWidth=320,
                        widthProperty='preferred',heightProperty='free',
                        uiScript=ui_script,closeCommand=close_cmd,visibleChangeCommand=vis_cmd,
                    )
                finally:
                    _pending_inspector_studio=None
                widget=_attach_inspector_workspace(studio)
                if widget is not None:
                    # Position floating window neatly beside Window 1 on initial open
                    if anchor is not None:
                        try:
                            top=widget.window()
                            atop=anchor.window()
                            if top is not None and atop is not None and top is not atop:
                                geo=atop.frameGeometry()
                                avail=top.screen().availableGeometry()
                                tx=geo.x()+geo.width()+10
                                if tx+top.width()>avail.right():
                                    tx=max(avail.left(),geo.x()-top.width()-10)
                                ty=max(avail.top(),min(geo.y(),avail.bottom()-top.height()))
                                top.move(tx,ty)
                        except Exception:
                            pass
                    return widget
        finally:
            if prev_parent:
                try:
                    c.setParent(prev_parent)
                except Exception:
                    pass
    except Exception:
        pass

    # Fallback standalone window
    def _sync_list():
        lw=_find_list()
        if lw is not None and not lw.closing:
            lw.queue()
    if _is_valid(_inspector_widget_ref):
        _inspector_widget_ref.select_studio(studio)
        _inspector_widget_ref.show()
        _inspector_widget_ref.raise_()
        _inspector_widget_ref.activateWindow()
        return _inspector_widget_ref
    app=SetsWindow(_maya_parent(),studio=studio,on_sync=_sync_list)
    app.setWindowFlags(app.windowFlags()|Qt.Window)
    app.resize(566,760)
    _inspector_widget_ref=app
    app.show()
    app.raise_()
    return app


def close_all():
    global _list_widget_ref,_inspector_widget_ref
    for wc in (INSPECTOR_WORKSPACE,LIST_WORKSPACE):
        try:
            if c.workspaceControl(wc,query=True,exists=True):
                c.workspaceControl(wc,edit=True,visible=False)
                c.deleteUI(wc,control=True)
        except Exception:
            pass
    for ref in (_inspector_widget_ref,_list_widget_ref):
        if _is_valid(ref):
            try:
                ref._remove_listeners()
                ref.close()
            except Exception:
                pass
    _inspector_widget_ref=None
    _list_widget_ref=None


def show():
    return show_list()
