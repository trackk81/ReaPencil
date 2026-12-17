"""Nonblocking Maya update dialog with live progress and automatic Maya restart."""
from .i18n import tr
import hashlib,json,os,shutil,subprocess,sys,threading
from pathlib import Path
from maya import cmds,utils,OpenMayaUI
from PySide6 import QtCore,QtWidgets
from shiboken6 import wrapInstance,isValid
from . import __version__,update_core

_window=None

class Updates(QtWidgets.QDialog):
    def __init__(self):
        super().__init__(wrapInstance(int(OpenMayaUI.MQtUtil.mainWindow()),QtWidgets.QWidget))
        self.setWindowTitle(tr('ReaPencil 업데이트'))
        self.resize(540,360)
        self.info=None
        self.busy=False
        self._phase='idle'
        self._progress_state=None
        self._bg_result=None
        self._cancel_event=None
        self._countdown_left=0
        self._countdown_version=''
        self._active_version=''
        self.root=Path(__file__).resolve().parents[2]
        base=Path(cmds.internalVar(userAppDir=True))/'ReaPencilUpdates'
        self.cache=base/hashlib.sha256(str(self.root).encode()).hexdigest()[:16]
        self.cache.mkdir(parents=True,exist_ok=True)
        self.seen_status=None
        self._worker_pid=None

        layout=QtWidgets.QVBoxLayout(self)
        layout.addWidget(QtWidgets.QLabel(tr('현재 버전 '+__version__+' · GitHub '+update_core.REPOSITORY)))
        self.status=QtWidgets.QLabel(tr('업데이트를 누르면 최신 버전을 확인하고 자동으로 다운로드합니다.'))
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        self.progress=QtWidgets.QProgressBar()
        self.progress.setRange(0,100)
        self.progress.setValue(0)
        self.progress.setTextVisible(True)
        self.progress.setAlignment(QtCore.Qt.AlignCenter)
        self.progress.setFixedHeight(22)
        layout.addWidget(self.progress)

        self.notes=QtWidgets.QPlainTextEdit()
        self.notes.setReadOnly(True)
        layout.addWidget(self.notes)

        self.hint=QtWidgets.QLabel(tr('새 버전이 확인되면 자동으로 다운로드한 뒤 Maya를 재실행하여 설치합니다.'))
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)

        row=QtWidgets.QHBoxLayout()
        layout.addLayout(row)
        self.action_button=QtWidgets.QPushButton(tr('업데이트'))
        self.action_button.clicked.connect(self._on_action)
        row.addWidget(self.action_button)
        self.cancel_button=QtWidgets.QPushButton(tr('취소'))
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self.cancel)
        row.addWidget(self.cancel_button)

        self._progress_timer=QtCore.QTimer(self)
        self._progress_timer.timeout.connect(self._render_progress)
        self._countdown_timer=QtCore.QTimer(self)
        self._countdown_timer.timeout.connect(self._countdown_tick)
        self.timer=QtCore.QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(1000)
        self.poll()

    def _has_active_pending(self,state=None):
        st=state if state is not None else self.pending()
        return bool(st and st.get('state') in ('starting','waiting_for_maya_exit','unconfirmed','installing'))

    def _sync_buttons(self,state=None):
        st=state if state is not None else self.pending()
        pending_wait=bool(st and st.get('state')=='waiting_for_maya_exit')
        pending_install=bool(st and st.get('state')=='installing')
        if self.busy:
            self.action_button.setText(tr('업데이트'))
            self.action_button.setEnabled(False)
            self.cancel_button.setEnabled(self._cancel_event is not None and not self._cancel_event.is_set())
            return
        if st and st.get('state') in ('starting','unconfirmed'):
            self.action_button.setText(tr('Update'))
            self.action_button.setEnabled(False)
            self.cancel_button.setEnabled(True)
        elif self._phase=='countdown' or pending_wait:
            self.action_button.setText(tr('지금 Maya 재실행'))
            self.action_button.setEnabled(True)
            self.cancel_button.setEnabled(True)
        elif pending_install:
            self.action_button.setText(tr('업데이트'))
            self.action_button.setEnabled(False)
            self.cancel_button.setEnabled(False)
        else:
            self.action_button.setText(tr('업데이트'))
            self.action_button.setEnabled(True)
            self.cancel_button.setEnabled(False)

    def _on_action(self):
        if self.busy:
            return
        if self._phase=='countdown' or self._has_active_pending():
            self.restart_maya()
            return
        self.start_update()

    def background(self,fn,done,on_cancel=None):
        self.busy=True
        self._bg_result=None
        self._sync_buttons()
        if not self._progress_timer.isActive():
            self._progress_timer.start(60)
        def task():
            cancelled=False
            try:
                value=fn();error=None
            except update_core.CancelledError:
                value=None;error=None;cancelled=True
            except Exception as exc:
                value=None;error=str(exc)
            self._bg_result=(done,on_cancel,value,error,cancelled)
        threading.Thread(target=task,daemon=True).start()

    def _finish_background(self,result):
        done,on_cancel,value,error,cancelled=result
        self._progress_timer.stop()
        self.busy=False
        self._cancel_event=None
        if cancelled:
            self._phase='idle'
            self.progress.setRange(0,100);self.progress.setValue(0)
            if on_cancel is not None:on_cancel()
            else:self.status.setText(tr('업데이트가 취소되었습니다.'))
            self._sync_buttons()
        elif error:
            self._phase='idle'
            self.progress.setRange(0,100);self.progress.setValue(0)
            self.status.setText(tr('업데이트 실패: '+error))
            self._sync_buttons()
        else:
            try:
                done(value)
            except Exception as exc:
                self._phase='idle'
                self.progress.setRange(0,100);self.progress.setValue(0)
                self.status.setText(tr('업데이트 실패: '+str(exc)))
                self._sync_buttons()

    def start_update(self):
        if self.busy:return
        existing=self.pending()
        if existing and existing.get('state') in ('starting','waiting_for_maya_exit','unconfirmed','installing'):
            self.seen_status=None
            self.poll()
            return
        self._countdown_timer.stop()
        self.progress.resetFormat()
        self.hint.setText(tr('New versions download automatically and restart Maya once ready.'))
        self._phase='checking'
        self._progress_state=None
        self.progress.setRange(0,0)
        self.status.setText(tr('GitHub에서 최신 정식 버전을 확인하고 있습니다…'))
        def done(info):
            self.info=info
            self.notes.setPlainText(info['notes'])
            if not info['available']:
                self._phase='idle'
                self.progress.setRange(0,100);self.progress.setValue(100)
                self.status.setText(tr('최신 버전입니다. (')+__version__+')')
                self._sync_buttons()
                return
            self._start_download(info)
        self.background(lambda:update_core.latest(__version__),done)

    # Keep check() as an alias for external callers.
    check=start_update

    def _start_download(self,info):
        info=dict(info)
        self._phase='staging'
        self._active_version=info['version']
        self._cancel_event=threading.Event()
        self._progress_state=('download',0,info['size'])
        self.progress.setRange(0,100);self.progress.setValue(0)
        self._render_progress()
        cancel_event=self._cancel_event
        def on_progress(phase,current,total):
            self._progress_state=(phase,current,total)
        def done(payload):
            self.progress.setRange(0,100);self.progress.setValue(100)
            self._schedule_worker(info,payload)
        self.background(lambda:update_core.stage(info,self.cache,progress=on_progress,cancel=cancel_event),done)

    def _render_progress(self):
        if self._bg_result is not None:
            result=self._bg_result
            self._bg_result=None
            self._finish_background(result)
            return
        state=self._progress_state
        if not state or not self.busy:return
        phase,current,total=state
        ver=self._active_version or (self.info['version'] if self.info else '')
        if phase=='download':
            pct=int(min(100,(current*100)//max(total,1)))
            if self.progress.maximum()!=100:self.progress.setRange(0,100)
            self.progress.setValue(pct)
            self.status.setText(tr('Downloading {version}… {percent}% ({downloaded:.1f} / {total:.1f} MB)').format(
                version=ver,percent=pct,downloaded=current/1024**2,total=total/1024**2))
        elif phase=='extract':
            pct=int(min(100,(current*100)//max(total,1)))
            if self.progress.maximum()!=100:self.progress.setRange(0,100)
            self.progress.setValue(pct)
            self.status.setText(tr('Extracting update package… {percent}%').format(percent=pct))
        elif phase=='verify':
            if current>=total:
                if self.progress.maximum()!=100:self.progress.setRange(0,100)
                self.progress.setValue(100)
            else:
                self.progress.setRange(0,0)
            self.status.setText(tr('Verifying update package…'))

    def _schedule_worker(self,info,payload):
        marker=json.loads((self.root/'reatoon-install.json').read_text(encoding='utf-8'))
        if not marker.get('modules_dir'):raise RuntimeError('설치 위치 정보가 없습니다. 최신 배포본으로 한 번 재설치하세요.')
        job_dir=payload.parent.parent
        for name in ('update_worker.py','update_core.py'):shutil.copy2(Path(__file__).parent/name,job_dir/name)
        exe=Path(sys.executable).parent/'mayapy.exe'
        if not exe.is_file():raise RuntimeError('Maya 2025 mayapy.exe를 찾을 수 없습니다.')
        maya_exe=Path(sys.executable).parent/'maya.exe'
        env_restore={
            'MAYA_SKIP_USERSETUP_PY':os.environ.get('MAYA_SKIP_USERSETUP_PY'),
            'PYTHONNOUSERSITE':os.environ.get('PYTHONNOUSERSITE'),
        }
        job=dict(
            version=info['version'],
            previous_version=__version__,
            payload=str(payload),
            install_dir=str(self.root),
            modules_dir=marker['modules_dir'],
            restart_maya=maya_exe.is_file(),
            maya_exe=str(maya_exe) if maya_exe.is_file() else '',
            env_restore=env_restore,
        )
        job_file=job_dir/'job.json'
        job_file.write_text(json.dumps(job,ensure_ascii=False),encoding='utf-8')
        environment=dict(os.environ,MAYA_SKIP_USERSETUP_PY='1',PYTHONNOUSERSITE='1')
        argv=[str(job_dir/'update_worker.py'),str(job_file)]
        bootstrap='import sys,runpy; sys.path.insert(0,'+json.dumps(str(job_dir),ensure_ascii=True)+'); sys.argv='+json.dumps(argv,ensure_ascii=True)+"; runpy.run_path(sys.argv[0],run_name='__main__')"
        if self._has_active_pending():raise RuntimeError(tr('Installation is already scheduled.'))
        with (job_dir/'worker.log').open('wb') as log:
            proc=subprocess.Popen([str(exe),'-s','-c',bootstrap],stdout=log,stderr=subprocess.STDOUT,
                             env=environment,creationflags=subprocess.CREATE_NO_WINDOW|subprocess.DETACHED_PROCESS,close_fds=True)
        try:
            record=dict(job=str(job_file),status=str(job_dir/'status.json'),
                        worker_pid=proc.pid,created=update_core.process_stamp(proc.pid))
            tmp=job_dir/'pending.tmp'
            tmp.write_text(json.dumps(record),encoding='utf-8')
            os.replace(tmp,self.cache/'pending.json')
        except Exception:
            (job_dir/'cancel').touch()
            raise
        self._worker_pid=proc.pid
        self._phase='starting'
        self.seen_status=None
        self.poll()

    def _worker_ready(self,version):
        # Only the initiating window can begin the restart countdown.
        self._worker_pid=None
        modified=False
        try:modified=bool(cmds.file(query=True,modified=True))
        except Exception:modified=False
        if modified:
            self._phase='waiting'
            self.status.setText(tr('Update {version} is ready. Choose whether to save your scene; Maya will restart automatically.').format(version=version))
            self._sync_buttons()
            QtCore.QTimer.singleShot(0,self._quit_maya)
        else:
            self._phase='countdown'
            self._countdown_left=2
            self._countdown_version=version
            self._update_countdown_text()
            self._sync_buttons()
            self._countdown_timer.start(1000)

    def _update_countdown_text(self):
        self.status.setText(tr('Download complete. Restarting Maya in {seconds}s to install {version}…').format(
            seconds=self._countdown_left,version=self._countdown_version))

    def _countdown_tick(self):
        self._countdown_left-=1
        if self._countdown_left>0:
            self._update_countdown_text()
            return
        self._countdown_timer.stop()
        self._phase='waiting'
        self._sync_buttons()
        QtCore.QTimer.singleShot(0,self._quit_maya)

    def restart_maya(self):
        self._countdown_timer.stop()
        self._phase='waiting'
        self._sync_buttons()
        QtCore.QTimer.singleShot(0,self._quit_maya)

    def _quit_maya(self):
        state=self.pending()
        if not state or state.get('state')!='waiting_for_maya_exit':
            return
        cmds.quit()
        # Reached only if user clicked Cancel on Maya's Save Changes dialog.
        if isValid(self):
            self._phase='waiting'
            self.seen_status=None
            self.poll()

    def pending(self):
        return update_core.pending_state(self.cache,__version__)

    def poll(self):
        try:
            state=self.pending()
            self._sync_buttons(state)
            if self.busy or not state:return
            st=state['state']
            if self._phase=='countdown':
                if st=='waiting_for_maya_exit':return
                self._countdown_timer.stop()
                self._phase='idle'
            signature=json.dumps(state,sort_keys=True)
            if signature==self.seen_status:return
            self.seen_status=signature
            if st=='waiting_for_maya_exit' and self._phase=='starting' and self._worker_pid==state.get('worker_pid'):
                # Keep the dialog available if another process would prevent
                # installation even after this Maya exits.
                if not any(p!=os.getpid() for p in state.get('blocking_pids',[])):
                    self._worker_ready(state['version'])
                    return
                self._worker_pid=None
                self._phase='waiting'
            if st not in ('waiting_for_maya_exit','starting'):
                self._worker_pid=None
                self._phase='idle'
            self.progress.setRange(0,100)
            self.progress.setValue(100 if st in ('starting','waiting_for_maya_exit','installing','installed') else 0)
            if st in ('starting','waiting_for_maya_exit','installing'):
                self.progress.setFormat(tr('Download verified · %p%'))
            else:
                self.progress.resetFormat()
            messages={
                'starting':tr('Starting installer. Keep Maya open until it is ready.'),
                'unconfirmed':tr('An older update cannot be confirmed. Cancel it before retrying.'),
                'interrupted':tr('The installer stopped or its files are missing. Click Update to retry.'),
                'waiting_for_maya_exit':tr('Waiting for Maya to close. After closing all Maya windows, ReaPencil will install and restart Maya.'),
                'installing':tr('Installing update…'),
                'installed':tr('Update installed. Current version: {version}').format(version=__version__),
                'cancelled':tr('Update cancelled.'),
                'error':tr('Installation failed: ')+state.get('error',''),
            }
            self.status.setText(messages.get(st,st))
            if st=='waiting_for_maya_exit':
                blockers=', '.join(state.get('blockers',[]))
                self.hint.setText(tr('Waiting for these processes to exit: ')+blockers if blockers else tr('Save your work and close all Maya windows.'))
            elif st in ('interrupted','error','unconfirmed'):
                self.hint.setText(tr('Update logs: ')+str(self.cache))
            elif st=='starting':
                self.hint.setText(tr('If the installer does not start, click Cancel and retry.'))
            elif st in ('cancelled','installed'):
                self.hint.setText('')
            self._sync_buttons(state)
        except Exception as error:
            self.status.setText(tr(str(error)))

    def cancel(self):
        if self.busy and self._cancel_event is not None:
            self._cancel_event.set()
            self.cancel_button.setEnabled(False)
            self.status.setText(tr('업데이트 취소 중…'))
            return
        self._countdown_timer.stop()
        self._worker_pid=None
        self._phase='idle'
        try:
            state=self.pending()
            if state and state['state'] in ('waiting_for_maya_exit','starting','unconfirmed'):
                _,job=update_core.pending_job(self.cache)
                job.with_name('cancel').touch()
            self.seen_status=None
            self.poll()
        except OSError as error:
            self.status.setText(tr(str(error)))

def show():
    global _window
    if _window is None or not isValid(_window):_window=Updates()
    _window.show();_window.raise_();_window.activateWindow()
    _window.poll()
    state=_window.pending() or {}
    if not _window.busy and _window._phase!='countdown' and not _window._has_active_pending(state) and state.get('state') not in ('interrupted','error'):
        _window.start_update()
    return _window

def close():
    global _window
    if _window is not None and isValid(_window):
        if _window._cancel_event is not None:_window._cancel_event.set()
        _window._progress_timer.stop()
        _window._countdown_timer.stop()
        _window.timer.stop()
        _window.close()
        _window.deleteLater()
    _window=None
