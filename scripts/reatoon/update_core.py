"""Public GitHub Releases transport and verified, bounded update staging."""
import hashlib,json,re,shutil,stat,tempfile,zipfile
from pathlib import Path,PurePosixPath
from urllib.request import Request,urlopen
from urllib.parse import urlparse,unquote

REPOSITORY='trackk81/ReaPencil'
LATEST='https://api.github.com/repos/'+REPOSITORY+'/releases/latest'
DEPENDENCIES={'numba':'0.61.2','llvmlite':'0.44.0'}
MAX_ARCHIVE=512*1024**2

class CancelledError(RuntimeError):
    """Raised when a user cancels an in-progress update download or extraction."""

def version(value):
    match=re.fullmatch(r'v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)',str(value))
    if not match:raise ValueError('정식 버전 번호가 아닙니다: '+str(value))
    return tuple(map(int,match.groups()))

def read_url(url,limit):
    if urlparse(url).scheme!='https':raise ValueError('HTTPS required')
    request=Request(url,headers={'User-Agent':'ReaPencil-updater','Accept':'application/vnd.github+json'})
    with urlopen(request,timeout=30) as response:
        if urlparse(response.geturl()).scheme!='https':raise ValueError('Insecure redirect')
        data=response.read(limit+1)
    if len(data)>limit:raise ValueError('Download exceeds size limit')
    return data

def release_info(data,current):
    if data.get('draft') or data.get('prerelease'):raise ValueError('정식 배포 버전만 설치할 수 있습니다.')
    tag=data['tag_name'];v=version(tag);name='ReaPencil-%d.%d.%d-Maya2025-Windows-x64.zip'%v
    matches=[a for a in data.get('assets',[]) if a['name']==name and a.get('state')=='uploaded']
    if len(matches)!=1:raise ValueError('Maya 2025 Windows x64 배포 파일이 없습니다.')
    asset=matches[0];url=asset['browser_download_url'];p=urlparse(url)
    if p.scheme!='https' or p.netloc!='github.com' or unquote(p.path)!='/'+REPOSITORY+'/releases/download/'+tag+'/'+name or p.query or p.fragment:
        raise ValueError('Unexpected release asset URL')
    digest=asset.get('digest') or ''
    if not re.fullmatch('sha256:[0-9a-fA-F]{64}',digest):raise ValueError('GitHub SHA-256 검증 정보가 없습니다. 수동 설치를 사용하세요.')
    size=asset.get('size',0)
    if not isinstance(size,int) or not 0<size<=MAX_ARCHIVE:raise ValueError('Invalid release size')
    return dict(version='.'.join(map(str,v)),available=v>version(current),url=url,name=name,
                sha256=digest[7:].lower(),size=size,notes=data.get('body','')[:30000],
                page='https://github.com/'+REPOSITORY+'/releases/tag/'+tag)

def latest(current):return release_info(json.loads(read_url(LATEST,2*1024**2)),current)

def safe_name(name):
    p=PurePosixPath(name)
    if not name or '\\' in name or ':' in name or p.is_absolute() or any(s in ('..','.') for s in name.split('/')):
        raise ValueError('Unsafe package path: '+name)
    if any(s.rstrip(' .')!=s or s.split('.')[0].upper() in {'CON','PRN','AUX','NUL',*(f'COM{i}' for i in range(1,10)),*(f'LPT{i}' for i in range(1,10))} for s in p.parts):
        raise ValueError('Invalid Windows package path')
    return p

def extract_verified(archive,destination,expected_version,progress=None,cancel=None):
    destination=Path(destination);destination.mkdir(parents=True,exist_ok=False)
    seen=set();roots=set();total=0
    with zipfile.ZipFile(archive) as zipped:
        entries=zipped.infolist()
        if len(entries)>10000:raise ValueError('Too many package files')
        # Validate the entire directory before writing any payload.
        for entry in entries:
            if cancel is not None and cancel.is_set():raise CancelledError('업데이트가 취소되었습니다.')
            p=safe_name(entry.filename.rstrip('/'));key=str(p).casefold()
            if key in seen:raise ValueError('Duplicate package path')
            seen.add(key);roots.add(p.parts[0]);total+=entry.file_size
            if stat.S_ISLNK(entry.external_attr>>16) or total>2*1024**3:raise ValueError('Invalid or oversized package')
        if len(roots)!=1:raise ValueError('Package must have exactly one root')
        root=destination/roots.pop()
        extracted=0;total_work=total if total>0 else max(len(entries),1)
        if progress is not None:progress('extract',0,total_work)
        for entry in entries:
            if cancel is not None and cancel.is_set():raise CancelledError('업데이트가 취소되었습니다.')
            target=destination.joinpath(*safe_name(entry.filename.rstrip('/')).parts)
            if entry.is_dir():target.mkdir(parents=True,exist_ok=True);continue
            target.parent.mkdir(parents=True,exist_ok=True)
            with zipped.open(entry) as source,target.open('wb') as out:
                while True:
                    if cancel is not None and cancel.is_set():raise CancelledError('업데이트가 취소되었습니다.')
                    chunk=source.read(256*1024)
                    if not chunk:break
                    out.write(chunk)
                    if total>0:
                        extracted+=len(chunk)
                        if progress is not None:progress('extract',extracted,total_work)
            if total<=0:
                extracted+=1
                if progress is not None:progress('extract',extracted,total_work)
        if progress is not None:progress('extract',total_work,total_work)
    if cancel is not None and cancel.is_set():raise CancelledError('업데이트가 취소되었습니다.')
    if progress is not None:progress('verify',0,1)
    verify_payload(root,expected_version)
    if progress is not None:progress('verify',1,1)
    return root

def verify_payload(root,expected_version):
    root=Path(root).resolve();manifest=json.loads((root/'SHA256SUMS.json').read_text(encoding='utf-8'))
    if (manifest.get('product'),manifest.get('version'),manifest.get('maya'),manifest.get('platform'))!=('ReaPencil',expected_version,'2025','Windows x64'):
        raise ValueError('잘못된 버전 또는 지원되지 않는 플랫폼입니다.')
    if manifest.get('update_protocol')!=1 or manifest.get('dependencies')!=DEPENDENCIES:
        raise ValueError('설치기 또는 의존성이 변경된 배포입니다. 수동 설치가 필요합니다.')
    listed=manifest['files'];actual={p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()}
    if actual!=set(listed)|{'SHA256SUMS.json'}:raise ValueError('Package manifest file set mismatch')
    for name,digest in listed.items():
        p=root.joinpath(*safe_name(name).parts)
        if p.is_symlink() or not p.resolve().is_relative_to(root) or hashlib.sha256(p.read_bytes()).hexdigest()!=digest:
            raise ValueError('Package checksum mismatch: '+name)
    for required in ('tools/install.py','plug-ins/reaPencil.py','scripts/reatoon/__init__.py'):
        if required not in listed:raise ValueError('Missing installer payload')
    return manifest

def stage(info,cache,progress=None,cancel=None):
    folder=Path(tempfile.mkdtemp(prefix='release-',dir=cache));archive=folder/info['name']
    try:
        if cancel is not None and cancel.is_set():raise CancelledError('업데이트가 취소되었습니다.')
        request=Request(info['url'],headers={'User-Agent':'ReaPencil-updater'})
        digest=hashlib.sha256();size=0;expected=info['size']
        if progress is not None:progress('download',0,expected)
        with urlopen(request,timeout=60) as source,archive.open('wb') as out:
            if urlparse(source.geturl()).scheme!='https':raise ValueError('Insecure download redirect')
            while True:
                if cancel is not None and cancel.is_set():raise CancelledError('업데이트가 취소되었습니다.')
                chunk=source.read(128*1024)
                if not chunk:break
                size+=len(chunk)
                if size>min(expected,MAX_ARCHIVE):raise ValueError('Download exceeds expected size')
                digest.update(chunk);out.write(chunk)
                if progress is not None:progress('download',size,expected)
        if cancel is not None and cancel.is_set():raise CancelledError('업데이트가 취소되었습니다.')
        if size!=expected or digest.hexdigest()!=info['sha256']:raise ValueError('다운로드 SHA-256 검증에 실패했습니다.')
        return extract_verified(archive,folder/'payload',info['version'],progress=progress,cancel=cancel)
    except Exception:
        shutil.rmtree(folder,ignore_errors=True)
        raise

# A pending pointer survives a Maya restart and sometimes a machine reboot.
# Never treat the pointer, or a missing status file, as worker readiness.
def process_stamp(pid):
    """Windows creation time for a live PID, 0 if dead, None if unknown."""
    import sys
    if sys.platform!='win32':return None
    import ctypes
    from ctypes import wintypes as wt
    k=ctypes.WinDLL('kernel32',use_last_error=True)
    k.OpenProcess.argtypes=[wt.DWORD,wt.BOOL,wt.DWORD]
    k.OpenProcess.restype=wt.HANDLE
    k.WaitForSingleObject.argtypes=[wt.HANDLE,wt.DWORD]
    k.WaitForSingleObject.restype=wt.DWORD
    k.GetProcessTimes.argtypes=[wt.HANDLE]+[ctypes.POINTER(wt.FILETIME)]*4
    k.CloseHandle.argtypes=[wt.HANDLE]
    handle=k.OpenProcess(0x100000|0x1000,False,pid)  # synchronize, query limited information
    if not handle:
        return 0 if ctypes.get_last_error()==87 else None
    try:
        wait=k.WaitForSingleObject(handle,0)
        if wait==0:return 0
        if wait!=258:return None
        times=[wt.FILETIME() for _ in range(4)]
        if not k.GetProcessTimes(handle,*(ctypes.byref(t) for t in times)):return None
        return (times[0].dwHighDateTime<<32)|times[0].dwLowDateTime
    finally:
        k.CloseHandle(handle)

def pending_job(cache):
    cache=Path(cache).resolve()
    record=json.loads((cache/'pending.json').read_text(encoding='utf8'))
    job=Path(record['job']).resolve()
    if (job.name!='job.json' or job.parent.parent!=cache or
        not job.parent.name.startswith('release-') or
        Path(record['status']).resolve()!=job.with_name('status.json')):
        raise ValueError('Unexpected update job path')
    return record,job

def pending_state(cache,current):
    if not (Path(cache)/'pending.json').is_file():return None
    try:
        record,job=pending_job(cache)
        status=job.with_name('status.json')
        state=json.loads(status.read_text(encoding='utf8')) if status.is_file() else {}
        if not isinstance(state,dict):return dict(state='interrupted')
        phase=state.get('state')
        if phase in ('installed','error','cancelled'):return state
        if phase not in (None,'waiting_for_maya_exit','installing'):
            return dict(state='interrupted')
        if phase!='installing' and job.with_name('cancel').exists():return dict(state='cancelled')
        data=json.loads(job.read_text(encoding='utf8'))
        if data['previous_version']!=current:
            # A manual installation superseded this job. The worker also
            # checks the previous version on disk before replacing files.
            return dict(state='installed' if data['version']==current else 'cancelled')
        pid=record.get('worker_pid')
        if not pid:
            # Legacy helpers have no identity. Never auto-quit for these.
            return dict(state='unconfirmed',version=data['version'])
        if type(pid)!=int or not 0<pid<=0xffffffff:return dict(state='interrupted')
        live=process_stamp(pid)
        if live==0 or (live and record.get('created') and live!=record['created']):
            # Check again in case the worker published its final result
            # between the first read and the process check.
            if status.is_file():
                final=json.loads(status.read_text(encoding='utf8'))
                if final.get('state') in ('installed','error','cancelled'):return final
            return dict(state='interrupted',log=str(job.with_name('worker.log')))
        if live is None:return dict(state='unconfirmed',version=data['version'])
        if not phase:return dict(state='starting',version=data['version'])
        if state.get('worker_pid')!=pid or state.get('version')!=data['version']:
            return dict(state='unconfirmed',version=data['version'])
        return state
    except (ValueError,KeyError,TypeError,AttributeError,FileNotFoundError):
        return dict(state='interrupted')
