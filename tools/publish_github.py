"""Publish reviewed runtime sources and a verified portable GitHub release.

Uses Git Credential Manager; never writes credentials into source or artifacts.
Run --prepare to review the exact source tree before publishing.
"""
import argparse,hashlib,json,os,re,shutil,subprocess,sys
from pathlib import Path
from urllib.request import Request,urlopen
from urllib.error import HTTPError
from urllib.parse import quote

ROOT=Path(__file__).resolve().parents[1]
REPO='trackk81/ReaPencil'
# Vendor runtimes ship in the installer; the public build scripts fetch pinned SDKs.
ASSET_ONLY_DLLS = {
    'nvngx_dlss.dll', 'nvngx_dlssd.dll', 'nvngx_dlssg.dll',
    'amd_fidelityfx_upscaler_dx12.dll', 'amd_fidelityfx_framegeneration_dx12.dll', 'libxess.dll',
}

def prepare():
    stage=ROOT/'validation/github_public_source';stage.mkdir(parents=True,exist_ok=True)
    for name in ('plug-ins/reaToon.py','scripts/revtoon_start.py','scripts/reatoon/plugin_migration.py','plug-ins/2025/nvngx_dlss.dll','plug-ins/2025/nvngx_dlssd.dll','plug-ins/2025/nvngx_dlssg.dll'):
        (stage/name).unlink(missing_ok=True)
    entries=[]
    for folder in ('scripts','plug-ins','rendererDesc'):
        entries.extend(p for p in (ROOT/folder).rglob('*') if p.is_file() and p.suffix in ('.py','.mel','.mll','.exe','.dll','.ogsfx','.ogsfh','.dxil','.hlsl','.hlsli','.xml') and p.name not in ASSET_ONLY_DLLS and '__pycache__' not in p.parts)
    entries.extend(ROOT/p for p in ['native/viewport_retained.cpp','native/viewport_retained227.cpp','native/viewport_fast.cpp','native/viewport_draw.cpp','native/viewport_preview_toon.cpp','native/live_ink.h','native/live_controls.h','native/live_viewer.cpp','native/live_packet.h','native/live_display.h','native/live_bridge.inl','native/rtx_engine.h','native/rtx_engine.cpp','native/render_view.cpp','native/mesh_export.cpp','native/cpu_profile_segments.h','native/cpu_brush.cpp','native/cpu_geometry.cpp','native/cpu_intersections.h','native/cpu_visibility.h',
        'tools/install.py','tools/package_portable.py','tools/publish_github.py','tools/build_native.ps1','tools/build_mesh_native.ps1','tools/build_brush_native.ps1','tools/build_cpu_native.ps1','tools/build_image_native.ps1','tools/build_toon.ps1',
        'distribution/README_PUBLIC.md','distribution/INSTALL_KO.md','distribution/INSTALL.cmd','distribution/CHECK.cmd','distribution/SETUP.py','distribution/CHECK.py',
        'docs/updates.md','docs/release_085.md','docs/release_086.md','docs/release_087.md','docs/release_088.md','docs/release_089.md','docs/release_0893.md','docs/release_0894.md','docs/release_0895.md','docs/release_0896.md','docs/release_0897.md','docs/release_0898.md','docs/release_0899.md','docs/release_090.md','docs/release_091.md','docs/release_092.md','docs/release_093.md','docs/release_094.md','docs/release_095.md','docs/release_096.md','docs/release_097.md','docs/release_098.md','docs/release_099.md','docs/release_100.md','docs/release_101.md','docs/release_102.md','docs/release_103.md','docs/release_104.md','docs/release_105.md','docs/release_106.md','docs/release_107.md','docs/release_108.md','docs/release_109.md','docs/release_110.md','docs/release_111.md','docs/release_112.md','docs/release_113.md','docs/release_114.md','docs/release_115.md','docs/release_116.md','docs/release_117.md','docs/release_118.md','docs/release_119.md','docs/release_1110.md','docs/release_1111.md','docs/release_1112.md','docs/release_1113.md','docs/release_1114.md','docs/release_1115.md','docs/release_013.md','docs/release_015.md','docs/release_016.md','docs/release_017.md','docs/release_018.md','docs/release_019.md','docs/release_020.md','docs/release_021.md','docs/release_022.md','tests/test_cpu_brush.py','tests/test_render_optimization.py','tests/test_i18n.py','tests/test_updates.py','tests/test_view_scope.py','tests/test_retained_geometry.py','tests/test_brush_profiles.py','tests/test_line_styles.py','tests/test_renderer.py','tests/test_dlss_frame_gen.py','tests/test_post_process.py','tests/test_udim.py','tests/test_rtx_motion_vectors.py','tests/test_displacement_normal_gate.py'])
    entries.extend(ROOT/p for p in (
        '.gitattributes', 'THIRD_PARTY_NOTICES.txt',
        'native/fsr_backend.cpp', 'native/fsr_backend.h', 'native/xess_upscaler.cpp', 'native/xess_upscaler.h',
        'tools/fetch_fsr_sdk.py', 'tools/get_xess_sdk.ps1',
        'docs/release_1116.md', 'tests/test_texture_budget.py', 'tests/test_texture_cache.py',
        'tests/test_retained_rigid_worker.py', 'tests/test_sheet_occlusion.py', 'tests/test_viewport_world_points.py',
        'docs/release_1117.md', 'docs/release_1118.md', 'docs/release_1119.md',
        'docs/release_1128.md', 'docs/release_1128_camera.md', 'docs/release_1128_shaders.md',
        'tests/native_rtx_program.cpp', 'native/rtx_pipeline.h', 'native/rtx_program.h', 'native/shader_progress.h', 'tests/native_shader_progress.cpp', 'native/proxy_mesh.h', 'tests/native_proxy_mesh.cpp', 'tests/native_live_packet.cpp',
        'tests/arnold_proxy_materials.py', 'tests/maya_live_hard_edges.py',
        'tests/maya_live_static_instances.py', 'tests/maya_shader_coverage.py',
        'tests/test_arnold_math.py', 'tests/test_live_edits.py',
        'native/gpu_ink.h',
        'native/maya_ink.inl',
        'native/live_object_edits.h',
        'native/live_settings.h', 'native/live_render.h', 'native/live_export.h', 'native/live_view_lut.h',
        'native/live_viewer.ico', 'native/live_viewer.rc',
        'docs/live-viewer.md',
        'docs/release_1122.md', 'docs/release_1123.md', 'docs/release_1124.md', 'docs/release_1125.md', 'docs/release_1126.md',
        'tests/test_live_settings.py',
        'tools/compare_live_ink.py',
        'tests/test_gpu_line_engine.py',
        'tests/test_live_ink_compare.py',
        'tests/test_resident_strokes.py',
        'tests/maya_live_viewer.py',
        'docs/release_1121.md', 'docs/wavefront-playback.md', 'tools/build_wavefront.py', 'tests/test_wavefront.py',
        'docs/release_1120.md', 'docs/arnold_preview.md', 'tests/maya_post_animation.py',
        'tests/maya_arnold_materials.py', 'tests/test_brush_map_geometry.py', 'tests/test_brush_maps.py',
        'tests/maya_arnold_ramp_parity.py', 'tests/maya_live_graph.py', 'tests/test_decoupled_async_editing.py',
        'tests/test_directional_drag.py', 'docs/release_1129.md',
        'tests/test_osl_expression.py', 'tests/maya_osl_materials.py',
        'tests/maya_osl_scene.py', 'docs/release_1130.md',
        'tests/maya_osl_geometry.py', 'tests/maya_osl_native.py', 'tests/maya_osl_source.py',
        'tests/test_osl_arnold_worker.py', 'tests/test_osl_bake.py', 'tests/test_osl_render.py',
        'docs/release_1131.md', 'docs/release_1132.md', 'tests/maya_osl_mix.py',
        'docs/release_1133.md', 'tests/maya_osl_drag.py',
        'docs/release_1134.md', 'tests/maya_osl_gpu.py', 'tests/test_osl_compiler.py',
        'docs/release_1135.md', 'tests/maya_line_parity.py', 'tests/maya_line_map_edits.py',
        'tests/maya_preview_gl.py', 'tests/native_live_line_parity.py', 'tests/test_line_parity.py',
        'tests/test_line_map_edits.py', 'tests/test_live_line_parity.py', 'tests/test_preview_line_parity.py',
        'docs/release_1136.md', 'tests/test_osl_direct.py', 'tests/maya_osl_direct.py',
        'tests/maya_procedural_gpu.py', 'tests/test_procedural_gpu.py', 'tests/test_uv_graph.py',
        'tests/maya_uv_graph.py', 'tests/maya_direct_probes.py', 'tests/maya_direct_brush_gl.py',
        'tests/test_direct_brush.py',
        'docs/release_1139.md', 'tests/maya_shared_osl.py', 'tests/test_osl_objects.py',
        'docs/release_1138.md', 'tests/maya_brush_sets.py', 'tests/maya_material_switch.py',
        'docs/release_1137.md', 'tests/maya_brush_hatch.py',
        'docs/release_1140.md', 'tests/maya_dynamic_materials.py', 'tests/maya_direct_graph_connections.py',
        'docs/release_1141.md', 'tests/maya_osl_graph_inputs.py',
        'docs/release_1142.md', 'docs/release_1143.md', 'docs/release_1144.md', 'docs/release_1145.md',
        'docs/release_1148.md', 'tests/maya_live_quality.py',
    ))
    entries.extend(p for p in (ROOT/'native/fsr_sdk').rglob('*.h') if p.is_file())
    entries.extend(p for p in (ROOT/'THIRD_PARTY_LICENSES').rglob('*')
                   if p.is_file() and p.name != '.gitattributes')
    expected=set()
    # Large unchanged upstream wheels & NVIDIA NGX DLLs are release assets, not Git history.
    for wheel in (ROOT/'distribution/wheels').glob('*.whl'):entries.append(wheel)
    for p in entries:
        relative=p.relative_to(ROOT);expected.add(relative.as_posix());target=stage/relative
        target.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(p,target)
    shutil.copy2(ROOT/'distribution/README_PUBLIC.md',stage/'README.md');expected.add('README.md')
    shutil.copy2(ROOT/'.gitignore', stage/'.gitignore');expected.add('.gitignore')
    # Preserve files already tracked in the public Git repo while still blocking accidental untracked staging files.
    tracked=set()
    if (stage/'.git').exists():
        tracked=set(subprocess.check_output(['git','ls-files'],cwd=stage,encoding='utf-8',errors='replace').splitlines())
    extra={p.relative_to(stage).as_posix() for p in stage.rglob('*') if p.is_file() and '.git' not in p.relative_to(stage).parts}-expected-tracked
    if extra:raise RuntimeError('Unexpected files in public staging: '+repr(sorted(extra)))
    for p in stage.rglob('*'):
        if not p.is_file() or '.git' in p.relative_to(stage).parts or p.suffix=='.whl':continue
        data=p.read_bytes()
        private_home=str(Path.home()).replace('\\','/').encode()
        if private_home in data.replace(b'\\',b'/') or re.search(rb'(?:gh[pousr]_[A-Za-z0-9]{25,}|github_pat_[A-Za-z0-9_]{30,}|-----BEGIN [A-Z ]*PRIVATE KEY)',data):
            raise RuntimeError('Private material in public staging: '+p.relative_to(stage).as_posix())
    result=dict(stage=str(stage),files=len(expected))
    (ROOT/'validation/github_public_review.json').write_text(json.dumps(result,indent=2))
    return stage

def credential():
    p=subprocess.run(['git','credential','fill'],input='protocol=https\nhost=github.com\nusername=trackk81\n\n',capture_output=True,text=True,timeout=30,
                     env=dict(os.environ,GIT_TERMINAL_PROMPT='0',GCM_INTERACTIVE='Never'))
    fields=dict(line.split('=',1) for line in p.stdout.splitlines() if '=' in line)
    if p.returncode or not fields.get('password'):raise RuntimeError('Log in with Git Credential Manager first.')
    return fields['password']

def publish(stage,notes):
    token=credential()
    def api(path,data=None,method=None,raw=None,content_type='application/json'):
        body=raw if raw is not None else (None if data is None else json.dumps(data).encode())
        req=Request(path if path.startswith('https://') else 'https://api.github.com'+path,data=body,
                    headers={'Authorization':'Bearer '+token,'Accept':'application/vnd.github+json','Content-Type':content_type,
                             'User-Agent':'ReaPencil-release-publisher','X-GitHub-Api-Version':'2022-11-28'},
                    method=method or ('GET' if body is None else 'POST'))
        try:
            with urlopen(req,timeout=120) as response:return json.load(response)
        except HTTPError as error:
            # Response text cannot include request authorization headers.
            raise RuntimeError('GitHub HTTP '+str(error.code)+': '+error.read(2000).decode(errors='replace')) from None
    who=api('/user');assert who['login']=='trackk81',who['login']
    try:repo=api('/repos/'+REPO)
    except RuntimeError as error:
        if 'HTTP 404' not in str(error):raise
        repo=api('/user/repos',dict(name='ReaPencil',private=False,description='ReaPencil for Maya 2025: GPU viewport lines, CPU rendering and in-app updates.',has_wiki=False))
    if repo['private'] or repo['full_name']!=REPO:raise RuntimeError('Unexpected repository target')
    def git(*args):return subprocess.check_output(['git',*args],cwd=stage,stderr=subprocess.STDOUT,encoding='utf-8',errors='replace').strip()
    if not (stage/'.git').exists():
        git('init','-b','main')
    git('config','user.name','trackk81');git('config','user.email',str(who['id'])+'+trackk81@users.noreply.github.com')
    if 'origin' not in git('remote').splitlines():git('remote','add','origin','https://github.com/'+REPO+'.git')
    if git('remote','get-url','origin')!='https://github.com/'+REPO+'.git':raise RuntimeError('Unexpected Git remote')
    git('add','--all')
    import ast
    tree=ast.parse((ROOT/'scripts/reatoon/__init__.py').read_text(encoding='utf-8'))
    version=next(ast.literal_eval(n.value) for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='__version__' for t in n.targets))
    if git('diff','--cached','--name-only'):git('commit','-m','ReaPencil '+version)
    git('push','-u','origin','main');head=git('rev-parse','HEAD')
    prefix='/repos/'+REPO;tag='v'+version
    try:release=api(prefix+'/releases/tags/'+tag)
    except RuntimeError as error:
        if 'HTTP 404' not in str(error):raise
        release=api(prefix+'/releases',dict(tag_name=tag,target_commitish=head,name='ReaPencil '+version,body=notes,draft=True,prerelease=False))
    name='ReaPencil-'+version+'-Maya2025-Windows-x64.zip'
    for path in (ROOT/'dist'/name,ROOT/'dist'/(name[:-4]+'.sha256')):
        data=path.read_bytes();digest=hashlib.sha256(data).hexdigest()
        existing=next((a for a in release.get('assets',[]) if a['name']==path.name),None)
        if existing:
            if existing.get('digest')!='sha256:'+digest:raise RuntimeError('Refusing to replace published asset: '+path.name)
            continue
        upload=release['upload_url'].split('{')[0]+'?name='+quote(path.name)
        asset=api(upload,raw=data,content_type='application/zip' if path.suffix=='.zip' else 'text/plain')
        if asset.get('digest')!='sha256:'+digest:raise RuntimeError('GitHub asset checksum mismatch')
    if release['draft']:release=api(prefix+'/releases/'+str(release['id']),dict(draft=False,make_latest='true'),method='PATCH')
    result=dict(repository=repo['html_url'],release=release['html_url'],commit=head,version=version)
    (ROOT/'validation/github_publication.json').write_text(json.dumps(result,indent=2))
    print(json.dumps(result,indent=2))

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--prepare',action='store_true');parser.add_argument('--notes-file',type=Path)
    args=parser.parse_args();stage=prepare()
    if args.prepare:print(str(stage))
    else:
        if not args.notes_file:parser.error('--notes-file is required')
        publish(stage,args.notes_file.read_text(encoding='utf-8'))
