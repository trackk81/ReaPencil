"""Install ReaToon in an ASCII Maya module path, preserving unrelated files."""
from __future__ import annotations
import argparse
import json
import sys
import os
from pathlib import Path
import shutil
import ast
import uuid
from datetime import datetime

ROOT = Path(__file__).resolve().parent.parent

def install(modules_dir=None, install_dir=None):
    if os.environ.get('MAYA_APP_DIR'):
        user_maya = Path(os.environ['MAYA_APP_DIR'])
    elif sys.platform == 'win32':
        user_maya = Path.home() / 'Documents' / 'maya'
    elif sys.platform == 'darwin':
        user_maya = Path.home() / 'Library' / 'Preferences' / 'Autodesk' / 'maya'
    else:
        user_maya = Path.home() / 'maya'
    modules = Path(modules_dir) if modules_dir else user_maya / 'modules'
    destination = Path(install_dir) if install_dir else user_maya / 'ReaToon'
    destination = destination.resolve()
    if sys.platform == 'win32' and not str(destination).isascii():
        raise ValueError('Choose an ASCII-only install path: Maya Windows Python plugin loading may fail with non-ASCII paths.')
    marker = destination / 'reatoon-install.json'
    if destination.exists() and any(destination.iterdir()) and not marker.exists():
        raise RuntimeError('Refusing to overwrite an unrecognized directory: ' + str(destination))
    files = [p for sub in ('scripts', 'plug-ins') for p in (ROOT / sub).rglob('*.py') if '__pycache__' not in p.parts]
    files += list((ROOT / 'rendererDesc').glob('*.xml'))
    files += list((ROOT / 'plug-ins').rglob('*.mll'))
    files += list((ROOT / 'plug-ins').rglob('*.dll'))
    files += list((ROOT / 'plug-ins').rglob('ReaPencilViewer.exe'))
    files += list((ROOT / 'plug-ins').rglob('ReaPencilOsl.exe'))
    files += list((ROOT / 'scripts').glob('*.mel'))
    files += list((ROOT / 'scripts').rglob('*.ogsfx'))
    files += list((ROOT / 'scripts').rglob('*.ogsfh'))
    files += list((ROOT / 'scripts').rglob('*.dxil'))
    files += list((ROOT / 'scripts' / 'reatoon' / 'icons').glob('*.png'))
    bs_dir = ROOT / 'scripts' / 'reatoon' / 'brush_studio'
    if bs_dir.is_dir():
        for ext in ('*.osl', '*.h', '*.dll', '*.mtd'):
            files += list(bs_dir.rglob(ext))
    osl_tpl = ROOT / 'scripts' / 'reatoon' / 'shaders' / 'rtx_osl_eval.hlsl'
    if osl_tpl.is_file():
        files.append(osl_tpl)
        files.extend(osl_tpl.parent.glob('*.hlsli'))
    if (ROOT / 'THIRD_PARTY_NOTICES.txt').is_file():
        files.append(ROOT / 'THIRD_PARTY_NOTICES.txt')
    files += [p for p in (ROOT / 'THIRD_PARTY_LICENSES').rglob('*') if p.is_file()]
    if not files or not (ROOT / 'plug-ins' / 'reaPencil.py').is_file():
        raise RuntimeError('Run this installer from a complete ReaToon distribution.')
    modules.mkdir(parents=True, exist_ok=True)
    destination.mkdir(parents=True, exist_ok=True)
    backup_root = destination / 'backups' / datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    copied = []
    payloads=[]
    for source in files:
        relative = source.relative_to(ROOT)
        target = destination / relative
        payloads.append((target,source.read_bytes()))
        copied.append(relative.as_posix())
    # Retired pre-release & removed Fast Preview entry points: back up and remove transactionally.
    retired = [
        'scripts/reatoon/osl_ipr.py',
        'plug-ins/reaToon.py',
        'scripts/revtoon_start.py',
        'scripts/reatoon/plugin_migration.py',
        'scripts/reatoon/fast_viewport.py',
        'scripts/reatoon/fast_targets.py',
        'scripts/reaPencilFastPreviewOptionBox.mel',
        'scripts/reatoon/shaders/fast_preview.ogsfx',
    ]
    for old_fast in (destination / 'plug-ins').rglob('reaPencilFast*.mll') if (destination / 'plug-ins').is_dir() else ():
        retired.append(old_fast.relative_to(destination).as_posix())
    retired.append('scripts/reatoon/osl_ipr.pyc')
    cache = destination / 'scripts' / 'reatoon' / '__pycache__'
    retired.extend(p.relative_to(destination).as_posix() for p in cache.glob('osl_ipr.*.pyc') if p.is_file())
    for name in retired:
        if (destination/name).is_file():payloads.append((destination/name,None))
    tree=ast.parse((ROOT/'scripts/reatoon/__init__.py').read_text(encoding='utf-8'))
    version=next(ast.literal_eval(n.value) for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='__version__' for t in n.targets))
    target_module = modules / 'ReaToon.mod'
    content = '+ ReaToon '+version+' ' + destination.as_posix() + '\nMAYA_RENDER_DESC_PATH+:=rendererDesc\n'
    payloads.append((target_module,content.encode('utf-8')))
    metadata=dict(product='ReaToon',display_name='ReaPencil',version=version,source=str(ROOT),files=copied,
                  modules_dir=str(modules.resolve()),install_dir=str(destination))
    payloads.append((marker,json.dumps(metadata,indent=2).encode('utf-8')))
    # Stage all replacements and retain every previous byte before committing.
    # A locked native DLL leaves the old installation usable after rollback.
    staged=[];applied=[]
    try:
        for index,(target,data) in enumerate(payloads):
            if data is None and not target.exists():continue
            if data is not None and target.exists() and target.read_bytes()==data:continue
            backup=None
            if target.exists():
                backup=backup_root/(str(index)+'-'+target.name)
                backup.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(target,backup)
            target.parent.mkdir(parents=True,exist_ok=True)
            temp=None
            if data is not None:
                temp=target.with_name(target.name+'.'+uuid.uuid4().hex+'.tmp');temp.write_bytes(data)
            staged.append((target,temp,backup))
        for target,temp,backup in staged:
            if temp is None:target.unlink()
            else:os.replace(temp,target)
            applied.append((target,backup))
    except Exception:
        errors=[]
        for target,backup in reversed(applied):
            try:
                if backup is None:target.unlink(missing_ok=True)
                else:
                    restore=target.with_name(target.name+'.restore.tmp');shutil.copy2(backup,restore);os.replace(restore,target)
            except Exception as error:errors.append(str(error))
        if errors:raise RuntimeError('Install rollback needs recovery from '+str(backup_root)+': '+'; '.join(errors))
        raise
    finally:
        for _,temp,_ in staged:
            if temp is not None:temp.unlink(missing_ok=True)
    print('Installed:', destination)
    print('Registered module:', target_module)
    print('In Maya Python: import reapencil_start; reapencil_start.launch()')
    return destination

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--modules-dir')
    parser.add_argument('--install-dir')
    args = parser.parse_args()
    install(args.modules_dir, args.install_dir)
