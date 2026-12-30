"""Build the portable runtime ZIP without workstation scenes, caches or reports."""
import ast,hashlib,json,shutil,tempfile
from pathlib import Path
from zipfile import ZipFile,ZIP_DEFLATED
ROOT=Path(__file__).resolve().parents[1]
version_ast=ast.parse((ROOT/'scripts/reatoon/__init__.py').read_text(encoding='utf-8'))
VERSION=next(ast.literal_eval(node.value) for node in version_ast.body if isinstance(node,ast.Assign)
             and any(isinstance(target,ast.Name) and target.id=='__version__' for target in node.targets))
NAME='ReaPencil-'+VERSION+'-Maya2025-Windows-x64'
stage=Path(tempfile.mkdtemp(prefix='ReaPencilDistribution_'))/NAME
stage.mkdir()
vendor_runtimes = {
    'amd_fidelityfx_upscaler_dx12.dll': 'aad4fccccb29084a655f9a4f9f613bd22c8c03fb4a0f8840148cc6543b4ccace',
    'amd_fidelityfx_framegeneration_dx12.dll': 'e6843252f58b0341a0d80f6a20bc0d840643ee95bc48c22cac08745344577bb6',
    'libxess.dll': '251659dd84a3e84de67c886a4186e01f3eca49b00641906fe38bb6b807e5d5b7',
    'nvngx_dlss.dll': 'd00b5b0ab29c3ca101b70c3a5ecb3a01b7ef33766a3383a28a18623083e6123e',
    'nvngx_dlssd.dll': 'b49435ae346f227feafe7bbe937d88277ea0ee7323975ec06488f377fdb46cee',
    'nvngx_dlssg.dll': '8d59d49b36410dd6b62fef2503a5871d347415bd85d943fa0848563a95dd50c7',
}
vendor_notices = (
    'amd-fsr-sdk-2.4.0/LICENSE.md',
    'amd-fsr-sdk-2.4.0/3rdpartynotice.md',
    'intel-xess-sdk-3.0.2/LICENSE.txt',
    'intel-xess-sdk-3.0.2/third-party-programs.txt',
    'nvidia-dlss-sdk-310.9.16/LICENSE.txt',
    'OpenShadingLanguage/LICENSE.md',
)

def copy(source,relative):
    target=stage/relative;target.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(source,target)
for folder in ('scripts','plug-ins','rendererDesc'):
    for path in (ROOT/folder).rglob('*'):
        if path.is_file() and path.suffix in ('.py','.mel','.mll','.exe','.dll','.xml','.ogsfx','.ogsfh','.dxil','.hlsl','.hlsli','.png','.osl','.h','.mtd') and '__pycache__' not in path.parts:
            if path.suffix == '.dll' and path.name.lower().startswith(('amd_fidelityfx_', 'libxess', 'libxefg', 'libxell', 'nvngx_')):
                continue
            copy(path,path.relative_to(ROOT))
for name in vendor_runtimes:
    relative = Path('plug-ins/2025') / name
    copy(ROOT / relative, relative)
copy(ROOT / 'THIRD_PARTY_NOTICES.txt', Path('THIRD_PARTY_NOTICES.txt'))
for name in vendor_notices:
    relative = Path('THIRD_PARTY_LICENSES') / name
    copy(ROOT / relative, relative)
copy(ROOT/'tools/install.py',Path('tools/install.py'))
copy(ROOT/'distribution/README_PUBLIC.md',Path('README.md'))
copy(ROOT/'docs/updates.md',Path('docs/updates.md'))
copy(ROOT/'docs/wavefront-playback.md',Path('docs/wavefront-playback.md'))
for path in sorted((ROOT/'docs').glob('release_*.md')):copy(path,Path('docs')/path.name)
for name in ('INSTALL.cmd','CHECK.cmd','SETUP.py','CHECK.py','INSTALL_KO.md'):
    copy(ROOT/'distribution'/name,Path(name))
    if name.endswith('.cmd'):
        p=stage/name;p.write_bytes(p.read_text(encoding='utf-8').replace('\r\n','\n').replace('\n','\r\n').encode('ascii'))
for path in (ROOT/'examples').glob('*.ma'):copy(path,Path('examples')/path.name)
notices=[]
for package in ('numba-0.61.2','llvmlite-0.44.0'):
    name=package+'-cp311-cp311-win_amd64.whl'
    path=ROOT/'distribution/wheels'/name
    copy(path,Path('wheels')/name)
    with ZipFile(path) as wheel:
        for entry in wheel.namelist():
            if not entry.endswith('/') and '.dist-info/' in entry and any(token in entry.upper() for token in ('LICENSE','COPYING','NOTICE')):
                target=stage/'THIRD_PARTY_LICENSES'/package/entry.split('.dist-info/',1)[1]
                target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(wheel.read(entry))
                notices.append(target.relative_to(stage).as_posix())
assert any('numba-' in p for p in notices) and any('llvmlite-' in p for p in notices)
for required in ('plug-ins/2025/ReaPencilOsl.exe', 'scripts/reatoon/osl_runtime.py',
                 'scripts/reatoon/osl_sources.py', 'scripts/reatoon/preview_picking.py',
                 'docs/release_1166.md', 'docs/release_1167.md',
                 'plug-ins/2025/ReaPencilViewer.exe', 'plug-ins/2025/reaPencilToon.mll',
                 'scripts/reatoon/live_members.py', 'scripts/reatoon/preview_members.py',
                 'scripts/reatoon/osl_noise.py', 'scripts/reatoon/proxy_field.py',
                 'scripts/reatoon/shaders/rtx_osl_noise.hlsli', 'scripts/reatoon/shaders/rtx_proxy_field.hlsli',
                 'scripts/reatoon/shaders/rtx_osl_eval.dxil', 'scripts/reatoon/shaders/rtx_pathtracer.dxil',
                 'scripts/reatoon/shaders/rtx_pick.hlsl', 'scripts/reatoon/shaders/rtx_pick.dxil',
                 'scripts/reatoon/shaders/rtx_osl_eval.hlsl', 'scripts/reatoon/shaders/rtx_vertex_pages.hlsli'):
    if not (stage / required).is_file():
        raise FileNotFoundError('Required file missing from package: ' + required)
files=sorted(p for p in stage.rglob('*') if p.is_file())
manifest=dict(product='ReaPencil',version=VERSION,platform='Windows x64',maya='2025',
              update_protocol=1,dependencies={'numba':'0.61.2','llvmlite':'0.44.0'},
              files={p.relative_to(stage).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in files})
for name, expected in vendor_runtimes.items():
    if manifest['files']['plug-ins/2025/' + name] != expected:
        raise ValueError('Redistributable SDK binary does not match the pinned upstream release: ' + name)
(stage/'SHA256SUMS.json').write_text(json.dumps(manifest,indent=2),encoding='utf-8')
destination=ROOT/'dist';destination.mkdir(exist_ok=True)
archive=destination/(NAME+'.zip')
with ZipFile(archive,'w',ZIP_DEFLATED,compresslevel=9) as zip:
    for path in sorted(stage.rglob('*')):
        if path.is_file():zip.write(path,(Path(NAME)/path.relative_to(stage)).as_posix())
digest=hashlib.sha256(archive.read_bytes()).hexdigest()
(destination/(NAME+'.sha256')).write_text(digest+'  '+archive.name+'\n',encoding='ascii')
with ZipFile(archive) as zip:assert zip.testzip() is None
result=dict(archive=str(archive),stage=str(stage),sha256=digest,bytes=archive.stat().st_size,files=len(manifest['files'])+1)
(ROOT/'validation').mkdir(exist_ok=True)
(ROOT/'validation/distribution_build.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
print(json.dumps(result,indent=2))
