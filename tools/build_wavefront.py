"""Build the single-sample playback kernels from the shared Arnold integrator.

Split only at named boundaries. Keep progressive rendering and the original
shader intact. Fail the build if the source layout no longer matches.
"""
import argparse
from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SH = ROOT / 'scripts/reatoon/shaders'


def generate():
    source = (SH / 'rtx_pathtracer.hlsl').read_text(encoding='utf8')
    def split(text, marker):
        if text.count(marker) != 1:
            raise ValueError('Review wavefront split at ' + marker)
        return text.split(marker)

    shared, body = split(source, '[numthreads(8, 8, 1)]\nvoid main(uint3 tid : SV_DispatchThreadID) {')
    init, loop = split(body, 'for (uint pathIter = 0u; pathIter < gMaxBounces + 10u; ++pathIter) {')
    _, loop = split(loop, 'SurfaceHit hit = traceClosest(rayOrig, rayDir, mask, rng);')
    shade, light = split(loop, 'float3 V = -rayDir;\n            float3 N = hit.shadN;')
    light, finish = split(light, 'rayDir = nextDir;\n        }\n\n        // Composite any')
    light = 'float3 V = -rayDir;\nfloat3 N = hit.shadN;' + light + 'rayDir = nextDir;'
    finish = '// Composite any' + finish
    finish = split(finish, '// Deterministic noise-free aiToon')[0] + 'float3 batchDiff' + split(finish, 'float3 batchDiff')[1]
    init = init.replace('for (uint s = 0u; s < spp; ++s) {', 'const uint s = 0;')
    # Save only variables live across a kernel boundary. Recreate the QMC
    # coordinates from pixel and sample indices instead of spilling them.
    common = 'const uint s=0, spp=1;\n'
    fields = []
    for line in init.splitlines():
        match = re.match(r'^(    |        )(?:const )?(float[234]?|uint|bool)\s+(\w+)\s*=', line)
        if not match:
            continue
        _, typ, name = match.groups()
        if not re.search(r'\b'+name+r'\b', shade+light+finish):
            continue
        if name in ('s', 'spp'):
            continue
        if name.startswith('qmc') or name in ('sampleSeq','sampleNum','pxSeed','maxToonTransLayers','dofActive'):
            common += line + '\n'
        else:
            fields.append((typ, name))
    common = 'uint sampleNum=gSampleIndex;\n'+common if 'uint sampleNum =' not in common else common
    decl = ''.join(f'    {t} {n};\n' for t,n in fields)
    load = ''.join(f'    {t} {n}=state.{n};\n' for t,n in fields)
    save = ''.join(f'    state.{n}={n};\n' for _,n in fields)
    stride = sum(int(t[-1]) if t[-1].isdigit() else 1 for t,_ in fields)*4
    if stride > 480:
        raise ValueError(f'Path state grew to {stride} bytes')
    shared = shared.replace('void evalAnalyticalLightsSplit(', '#include "wave_reservoir.hlsli"\nvoid evalAnalyticalLightsSplit(')
    if shared.count('            if (restCount == 1u) {') != 1:
        raise ValueError('Review primary direct light selection')
    shared = shared.replace('            if (restCount == 1u) {', '''
            if (wfUseDI && resW0 > 1e-8f) {
                uint winner=resIdx0;
                float scale=wSumRest/resW0;
                reuseDI(winner,scale,pos,N,objId,topIdx);
                if(wfMergedDI || restCount==1u || resW1<=1e-8f){
                    evalIds[evalCount]=winner;
                    evalScales[evalCount++]=scale;
                }else{
                    // Preserve the two local candidates at disocclusions.
                    evalIds[evalCount]=resIdx0;
                    evalScales[evalCount++]=0.5*wSumRest/resW0;
                    evalIds[evalCount]=resIdx1;
                    evalScales[evalCount++]=0.5*wSumRest/resW1;
                }
            } else if (restCount == 1u) {''')
    light = light.replace('float3 directTot = throughput * (directD + directS);','''
                if ((wfMode & 2) && bounce==1 && state.giEligible && pathIter==1)
                    directD=reuseGI(id,state.giOrigin,prevN,prevObjId,firstMotionVec,hit,directD);
                float3 directTot = throughput * (directD + directS);''')
    light = light.replace('bool sampledSpec = (lobeType == 1u);', '''
            bool sampledSpec = (lobeType == 1u);
            if (pathIter==0 && lobeType==0 && !inMedium) {
                state.giOrigin=hit.pos;
                state.giEligible=true;
            }''')
    # Split the integrator after liveness analysis so medium and random
    # walk state survives every dispatch. Require unique control boundaries.
    volume, shade = split(shade, '// BSDF-sampled bounce rays')
    shade = '// BSDF-sampled bounce rays' + shade
    clamp = volume[volume.index('float baseIndClamp'):volume.index('// Interior homogeneous')]
    # Visibility is traced by the Shadow queue before Shade, including
    # for emissive hits that terminate before Light.
    head_sky, tail_sky = split(shade, 'contrib *= traceShadowTransmittanceRGB(rayOrig, rayDir, 1e15f, inVolMesh, volMeshMatId);')
    shade = clamp + head_sky + 'contrib *= shadows[id].diffuse;' + tail_sky
    # Both lobes integrate the same medium with identical RNG and throughput.
    # Route the result after integration to avoid two inlined copies.
    head, calls = split(volume, '                if (pathIsPrimarySpec) {')
    calls, tail = split(calls, '            // Crossing an aiStandardVolume')
    spec = calls.splitlines()[1].strip()
    if calls.count('integrateMeshVolumeSegment(') != 2 or spec.replace('radSpec', 'radDiff') not in calls:
        raise ValueError('Review mesh volume routing')
    volume = head + """
                float3 radiance = pathIsPrimarySpec ? radSpec : radDiff;
                """ + spec.replace('radSpec', 'radiance') + """
                if(pathIsPrimarySpec) radSpec=radiance;
                else radDiff=radiance;
            }

            // Crossing an aiStandardVolume""" + tail
    prefix, walk = split(light, 'if (lobeType == 3u) {')
    walk, suffix = split(walk, 'if (lobeType == 2u) {')
    sss = walk.replace('throughput *= bsdfWeight;', '').rstrip()
    if not sss.endswith('}'):
        raise ValueError('Review SSS exit')
    sss = sss[:-1]
    light = prefix + '''
            if(lobeType==3u){
                throughput *= bsdfWeight;
                rayDir=nextDir;
                hits[id].shadN=N;
                enqueue(5,id);
                break;
            }
            if (lobeType == 2u) {''' + suffix

    # Preserve sampling, MIS and the order of summation. Delay only visibility.
    def replace_span(text, start, end, replacement):
        before, after = split(text, start)
        a, b = split(after, end)
        return before + replacement + b

    pre, analytic = split(shared, 'void evalAnalyticalLightsSplit(')
    analytic, post = split(analytic, 'float3 evalSssExitDirect(')
    for direction, distance, end, terms in (
            ('mlL','mlDist','outSpec += fS * baseLi * wMisS;', 'fD*baseLi*wMisD,fS*baseLi*wMisS'),
            ('L','dist','outSpec += fS * wLi;', 'fD*wLi,fS*wLi')):
        call = f'vis = traceShadowTransmittanceRGB(shadowOrig, {direction}, {distance}, inVolMesh, volMeshMatId);'
        before, after = split(analytic, call)
        analytic = before[:before.rindex('if (!em.skipDirectShadow && (lt.flags & 8u) != 0u)')] + after[after.index('if (any(vis > 0.0f))'):]
        start = 'outDiff += fD * baseLi * wMisD;' if direction=='mlL' else 'outDiff += fD * wLi;'
        analytic = replace_span(analytic,start,end,
            f'emitShadow({direction},{distance},(!em.skipDirectShadow && (lt.flags&8u))?saturate(lt.shadowDensity):0,{terms});')
    shared = pre + '#include "wave_queues.hlsli"\nvoid evalAnalyticalLightsSplit(' + analytic + 'float3 evalSssExitDirect(' + post
    direct, rest = split(light, 'rng, directD, directS);')
    direct += 'rng, directD, directS);'
    gather, rest = split(rest, '// 2. Direct SkyDome')
    sky, scatter = split(rest, '// 3. Indirect Bounce')
    sky = '// 2. Direct SkyDome' + sky
    sky = split(sky,'float3 vis = (skyCastShd && !em.skipDirectShadow) ?')[0] + '''
                        float3 scale=throughput*skyRad*(ndotl/skyPdf);
                        emitShadow(Lsky,1e15f,(skyCastShd && !em.skipDirectShadow)?1:0,fD*scale,fS*scale);
                    }
                }
            }'''
    direct += '\n    uint analyticCount=shadowCount;\n' + sky
    scatter = gather + '''
    if(state.shadowTotal>state.analyticCount){
        ShadowWork sky=shadows[shadowSlot(id,state.analyticCount)];
        if(!bounce){
            radDiff+=sky.diffuse;
            radSpec+=sky.specular;
        }else{
            float3 contribution=sky.diffuse+sky.specular;
            float peak=max(contribution.x,max(contribution.y,contribution.z));
            if(effClamp>0 && peak>effClamp)contribution*=effClamp/peak;
            if(pathIsPrimarySpec)radSpec+=contribution;
            else radDiff+=contribution;
        }
    }
    // 3. Indirect Bounce''' + scatter
    # The Shade pass has no history lookup. Its fourth root constant
    # holds an ordered mask of quad lights. Preserve MIS over all lights.
    head, area = split(shared, 'float3 evalAreaLightRayHits(')
    first, rest = split(area, 'if (!isLightLinked(prevObjId, i)) continue;')
    start = first.rindex('    for (uint i = 0u; i < gLightCount; ++i) {')
    shared = head + 'float3 evalAreaLightRayHits(' + first[:start] + '''
    uint candidates = wfValid;
    for (uint next = 0u; next < gLightCount;) {
        uint i;
        if (gLightCount <= 32u) {
            if (!candidates) break;
            i = firstbitlow(candidates);
            candidates &= candidates - 1;
        } else {
            i = next++;
        }
        if (!isLightLinked(prevObjId, i)) continue;''' + rest
    template = (SH / 'wavefront.hlsli').read_text(encoding='utf8')
    # A whole-struct UAV assignment causes DXC to write every field, even
    # if the stage never touched it. Conservatively keep every reference
    # (including out/inout arguments), plus fields updated by resumePath.
    for stage, fragment in [('volume', volume), ('shade', shade),
                            ('scatter', scatter), ('sss', sss)]:
        names = {'bounce', 'justCrossedVol'}
        names.update(re.findall(r'\b\w+\b', fragment))
        live = [n for _, n in fields if n in names]
        if stage == 'scatter':
            live.extend(['giEligible', 'giOrigin'])
        # These inputs are read only in the corresponding Arnold fragments.
        immutable = {
            'shade': 'prevObjId prevN pathIsPrimarySpec camRayOrig crossedPrimaryVolMesh',
            'volume': 'pathIsPrimarySpec primaryRough inMedium medDepth medSigmaA medSigmaS medAniso camRayOrig',
        }.get(stage, '').split()
        guarded = {}
        if stage == 'shade':
            guarded['guides'] = 'firstAlbedo firstRrDiffAlbedo firstRrSpecAlbedo firstRoughness firstNormal passGuideThrough'.split()
            guarded['primary'] = ('firstLinDepth firstNdcDepth firstCompDepth firstMotionVec '
                                  'sampleAlbedo sampleNormal primaryRough sampleVolFog sampleDidVolFog '
                                  'toonColorAccum toonTransRemain foldedToonColor foldedToonTrans '
                                  'hasToonDepth sampleWasPureToon toonTransLayers').split()
        def emit(keys):
            return '\n'.join(f'    paths[id].{n}=state.{n};' for n in keys)
        stores = emit(n for n in live if n not in immutable and
                      not any(n in group for group in guarded.values()))
        for condition, group in guarded.items():
            stores += f'\n    if({condition}){{\n{emit(group)}\n    }}'
        template = template.replace('@store_'+stage+'@', stores)
    for key, value in dict(fields=decl, common=common, init=init, load=load, save=save,
                           shade=shade, volume=volume, light=direct, scatter=scatter, sss=sss, finish=finish).items():
        if '@'+key+'@' not in template:
            raise ValueError(key)
        template = template.replace('@'+key+'@', value)
    return shared + template


def uniform_volume(source):
    # Compile the same integrator with two scene-wide facts. Interior
    # absorption, scattering, shadow rays and step counts remain intact.
    for marker, replacement in (
        ('bool hasNoise = (vm.transProjLayer >= 0);', 'const bool hasNoise = false;'),
        ('if (!didAtmoVol && bounce == 0u && gVolFogMode != 0u)', 'if (false)'),
        ('void Volume(', 'void VolumeUniform('),
    ):
        if source.count(marker) != 1:
            raise ValueError('Review uniform volume specialization at ' + marker)
        source = source.replace(marker, replacement)
    return source


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('dxc')
    parser.add_argument('output', type=Path)
    parser.add_argument('entries', nargs='*')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp)/'playback.hlsl'
        code = generate()
        source.write_text(code, encoding='utf8')
        for entry in args.entries or ['Generate','Intersect','Shade','Light','Resolve','Schedule','Volume','Shadow','Scatter','Subsurface','GroupPaths','VolumeUniform']:
            shader = SH / 'wave_schedule.hlsl' if entry == 'Schedule' else source
            if entry == 'VolumeUniform':
                shader = Path(tmp)/'uniform.hlsl'
                shader.write_text(uniform_volume(code), encoding='utf8')
            subprocess.run([args.dxc,'-T','cs_6_5','-O3','-I',SH,'-E',entry,
                            '-Fo',args.output/('wave'+entry+'.dxil'),shader],check=True)
