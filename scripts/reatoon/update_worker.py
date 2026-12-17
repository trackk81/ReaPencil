"""Detached update installer: waits for Maya, installs, and optionally restarts Maya."""
import ctypes,importlib.util,json,os,subprocess,sys,time,traceback
from pathlib import Path

def blocking_processes():
    if sys.platform!='win32':raise RuntimeError('Windows Maya 2025 only')
    from ctypes import wintypes as w
    class Entry(ctypes.Structure):
        _fields_=[('size',w.DWORD),('usage',w.DWORD),('pid',w.DWORD),('heap',ctypes.c_size_t),('module',w.DWORD),('threads',w.DWORD),('parent',w.DWORD),('priority',w.LONG),('flags',w.DWORD),('exe',w.WCHAR*260)]
    k=ctypes.WinDLL('kernel32',use_last_error=True)
    k.CreateToolhelp32Snapshot.argtypes=[w.DWORD,w.DWORD];k.CreateToolhelp32Snapshot.restype=w.HANDLE
    for name in ('Process32FirstW','Process32NextW'):
        getattr(k,name).argtypes=[w.HANDLE,ctypes.POINTER(Entry)];getattr(k,name).restype=w.BOOL
    k.CloseHandle.argtypes=[w.HANDLE];k.CloseHandle.restype=w.BOOL
    handle=k.CreateToolhelp32Snapshot(2,0)
    if handle==ctypes.c_void_p(-1).value:raise ctypes.WinError(ctypes.get_last_error())
    try:
        e=Entry();e.size=ctypes.sizeof(e)
        if not k.Process32FirstW(handle,ctypes.byref(e)):raise ctypes.WinError(ctypes.get_last_error())
        blockers=[]
        while True:
            if e.pid!=os.getpid() and e.exe.casefold() in ('maya.exe','mayabatch.exe','mayapy.exe','reapencilviewer.exe'):
                blockers.append((e.exe,e.pid))
            if not k.Process32NextW(handle,ctypes.byref(e)):
                if ctypes.get_last_error()!=18:raise ctypes.WinError(ctypes.get_last_error())
                return sorted(blockers)
    finally:k.CloseHandle(handle)

def maya_running():
    return bool(blocking_processes())

def _launch_maya(maya_exe,env_restore=None,launcher=None):
    exe=Path(maya_exe)
    if not exe.is_file() or exe.name.casefold()!='maya.exe':
        return False
    launch_env=dict(os.environ)
    if isinstance(env_restore,dict):
        for key,val in env_restore.items():
            if val is None:launch_env.pop(key,None)
            else:launch_env[key]=str(val)
    else:
        launch_env.pop('MAYA_SKIP_USERSETUP_PY',None)
        launch_env.pop('PYTHONNOUSERSITE',None)
    if launcher is not None:
        launcher(str(exe),launch_env)
        return True
    flags=0
    if sys.platform=='win32':
        flags=getattr(subprocess,'DETACHED_PROCESS',0)|getattr(subprocess,'CREATE_NEW_PROCESS_GROUP',0)
    subprocess.Popen([str(exe)],env=launch_env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL,creationflags=flags,close_fds=True)
    return True

def main(job_path,running=blocking_processes,sleep=time.sleep,notify=True,launcher=None):
    if __package__:
        from .update_core import verify_payload
    else:
        from update_core import verify_payload
    job_path=Path(job_path);job=json.loads(job_path.read_text(encoding='utf-8'));status=job_path.with_name('status.json')
    def report(state,**extra):
        temp=status.with_suffix('.tmp')
        message=dict(state=state,version=job['version'],worker_pid=os.getpid(),**extra)
        temp.write_text(json.dumps(message,ensure_ascii=False),encoding='utf-8')
        for attempt in range(5):
            try:
                os.replace(temp,status)
                return
            except PermissionError:
                if attempt==4:raise
                sleep(.05)
    try:
        deadline=time.monotonic()+24*3600
        last=None
        while True:
            if job_path.with_name('cancel').exists():report('cancelled');return
            active=running()
            if not active:break
            blockers=active if isinstance(active,list) else []
            if blockers!=last:
                report('waiting_for_maya_exit',blockers=[f'{name} (PID {pid})' for name,pid in blockers],
                       blocking_pids=[pid for _,pid in blockers])
                last=blockers
            if time.monotonic()>deadline:raise RuntimeError('24시간 내 Maya가 종료되지 않아 설치를 취소했습니다.')
            sleep(0.5)
        if job_path.with_name('cancel').exists():report('cancelled');return
        # Allow Windows a brief moment to release plugin/DLL handles after process exit.
        sleep(0.5)
        if job_path.with_name('cancel').exists():report('cancelled');return
        root=Path(job['payload']);verify_payload(root,job['version'])
        target=Path(job['install_dir']);previous=json.loads((target/'reatoon-install.json').read_text())
        if previous['version']!=job['previous_version']:raise RuntimeError('설치 버전이 다른 설치 작업으로 변경되었습니다. 업데이트를 다시 확인하세요.')
        if job_path.with_name('cancel').exists():report('cancelled');return
        report('installing')
        spec=importlib.util.spec_from_file_location('reapencil_update_installer',root/'tools/install.py')
        installer=importlib.util.module_from_spec(spec);spec.loader.exec_module(installer)
        for attempt in range(4):
            try:
                if job_path.with_name('cancel').exists():report('cancelled');return
                installer.install(modules_dir=job['modules_dir'],install_dir=target)
                break
            except PermissionError:
                if attempt>=3:raise
                sleep(1.0)
        restarted=False
        if job.get('restart_maya') and job.get('maya_exe'):
            try:
                restarted=_launch_maya(job['maya_exe'],env_restore=job.get('env_restore'),launcher=launcher)
            except Exception:
                traceback.print_exc()
                restarted=False
        if restarted:
            report('installed',restarted=True,message='업데이트가 완료되어 Maya를 다시 실행했습니다.')
        else:
            report('installed',restarted=False,message='Maya를 다시 실행하세요.')
            if notify and sys.platform=='win32':
                ctypes.windll.user32.MessageBoxW(None,'ReaPencil '+job['version']+' 업데이트 설치가 완료되었습니다.\nMaya를 다시 실행하세요.','ReaPencil 업데이트',0x40)
    except Exception:
        report('error',error=traceback.format_exc())
        if notify and sys.platform=='win32':
            ctypes.windll.user32.MessageBoxW(None,'업데이트 설치에 실패했습니다.\n업데이트 창에서 상세 내용을 확인하세요.','ReaPencil 업데이트',0x10)
        raise

if __name__=='__main__':main(sys.argv[1])
