param(
    [string]$MayaRoot='C:\Program Files\Autodesk\Maya2025',
    [string]$OutputName='reaPencilToon.mll',
    [switch]$SkipShaderCompile,
    [switch]$SkipDLSS
)
$ErrorActionPreference='Stop'
$MayaRoot = (Resolve-Path -LiteralPath $MayaRoot).Path
$root=Split-Path -Parent $PSScriptRoot
$nativeDir=Join-Path $root 'native'
$shaderDir=Join-Path $root 'scripts\reatoon\shaders'
$sdkArgs = @('--fetch-missing')
if (!$SkipDLSS) { $sdkArgs += '--include-dlss' }
# mayapy uses the local code page for command-line paths on Windows.
Push-Location -LiteralPath $PSScriptRoot
try {
    & (Join-Path $MayaRoot 'bin\mayapy.exe') -s fetch_fsr_sdk.py @sdkArgs
    if ($LASTEXITCODE -ne 0) { throw 'Failed to verify or restore the native SDK dependencies' }
} finally {
    Pop-Location
}
$xessSdk = & (Join-Path $PSScriptRoot 'get_xess_sdk.ps1')

# Compile DXR 1.1 HLSL shaders -> DXIL if dxc.exe is available
$dxc = Get-ChildItem 'C:\Program Files (x86)\Windows Kits\10\bin' -Recurse -Filter 'dxc.exe' -ErrorAction SilentlyContinue |
    Where-Object { $_.FullName -like '*\x64\dxc.exe' } |
    Sort-Object FullName -Descending |
    Select-Object -First 1 -ExpandProperty FullName
if (!$SkipShaderCompile -and $dxc -and (Test-Path (Join-Path $shaderDir 'rtx_pathtracer.hlsl'))) {
    Push-Location $shaderDir
    try {
        & $dxc -T cs_6_5 -E main -O3 -Fo live_ink.dxil live_ink.hlsl
        if ($LASTEXITCODE -ne 0) { throw 'DXC failed on live_ink.hlsl' }
        & $dxc -T cs_6_5 -E main -O3 -Fo rtx_pathtracer.dxil rtx_pathtracer.hlsl
        if ($LASTEXITCODE -ne 0) { throw 'DXC failed on rtx_pathtracer.hlsl' }
        & $dxc -T cs_6_5 -E main -O3 -D RP_OPAQUE_SCENE=1 -Fo rtx_opaque.dxil rtx_pathtracer.hlsl
        if ($LASTEXITCODE -ne 0) { throw 'DXC failed on opaque path tracer' }
        $variants = [ordered]@{
            surface = @('RP_COMPACT', 'RP_NO_OSL', 'RP_GRAPH_DIRECT', 'RP_NO_FILM', 'RP_LOCAL_LIGHTS', 'RP_NO_MESH_VOLUME', 'RP_SIMPLE_SHADOW', 'RP_FLAT')
            uv = @('RP_COMPACT', 'RP_NO_OSL', 'RP_GRAPH_DIRECT', 'RP_NO_FILM', 'RP_NO_MESH_VOLUME', 'RP_RAMP_SHADOW')
            image = @('RP_COMPACT', 'RP_NO_OSL', 'RP_NO_MESH_VOLUME', 'RP_RAMP_SHADOW', 'RP_FILE_SHADOW', 'RP_NO_TOON')
            graph = @('RP_COMPACT', 'RP_NO_OSL', 'RP_GRAPH_DIRECT', 'RP_NO_FILM', 'RP_LOCAL_LIGHTS', 'RP_NO_TOON', 'RP_UV_TRANSMISSION', 'RP_NO_MESH_VOLUME')
            uniform = @('RP_COMPACT', 'RP_NO_OSL', 'RP_GRAPH_DIRECT', 'RP_NO_FILM', 'RP_LOCAL_LIGHTS', 'RP_NO_TOON', 'RP_UV_TRANSMISSION', 'RP_UNIFORM_VOLUME')
            solid = @('RP_OPAQUE_SCENE', 'RP_NO_OSL', 'RP_NO_MESH_VOLUME')
            alpha = @('RP_SIMPLE_SHADOW', 'RP_NO_OSL', 'RP_NO_MESH_VOLUME')
            ramp = @('RP_RAMP_SHADOW', 'RP_NO_OSL', 'RP_NO_MESH_VOLUME')
            alpha_osl = @('RP_SIMPLE_SHADOW', 'RP_NO_MESH_VOLUME')
            volume = @('RP_SIMPLE_SHADOW')
            direct = @('RP_NO_OSL', 'RP_GRAPH_DIRECT')
            mapped = @('RP_NO_OSL')
        }
        foreach ($variant in $variants.Keys) {
            $defines = @(foreach ($flag in $variants[$variant]) { "-D$flag=1" })
            & $dxc -T cs_6_5 -E main -O3 @defines -Fo "rtx_$variant.dxil" rtx_pathtracer.hlsl
            if ($LASTEXITCODE -ne 0) { throw "DXC failed on variant $variant" }
        }
        & $dxc -T cs_6_5 -E main -O3 -Fo rtx_denoise.dxil rtx_denoise.hlsl
        if ($LASTEXITCODE -ne 0) { throw 'DXC failed on rtx_denoise.hlsl' }
        & (Join-Path $MayaRoot 'bin/mayapy.exe') -s ../../../tools/build_wavefront.py $dxc .
        if ($LASTEXITCODE -ne 0) { throw 'Failed to build wavefront playback shaders' }
        Write-Output "Compiled DXR 1.1 shaders (rtx_pathtracer.dxil, rtx_denoise.dxil)"
    } finally {
        Pop-Location
    }
}

$build=Join-Path $env:TEMP ('ReaPencilToonBuild_'+[guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $build | Out-Null
Copy-Item -LiteralPath (Join-Path $nativeDir 'viewport_preview_toon.cpp') -Destination (Join-Path $build 'viewport_preview_toon.cpp')
Copy-Item -LiteralPath (Join-Path $nativeDir 'rtx_engine.h') -Destination (Join-Path $build 'rtx_engine.h')
Copy-Item -LiteralPath (Join-Path $nativeDir 'rtx_engine.cpp') -Destination (Join-Path $build 'rtx_engine.cpp')
Copy-Item -LiteralPath (Join-Path $nativeDir 'live_viewer.ico') -Destination (Join-Path $build 'live_viewer.ico')
Copy-Item -LiteralPath (Join-Path $nativeDir 'live_viewer.rc') -Destination (Join-Path $build 'live_viewer.rc')
foreach ($header in @('rtx_program.h','rtx_pipeline.h')) {
    Copy-Item -LiteralPath (Join-Path $nativeDir $header) -Destination $build
}
$dlssIncSrc = Join-Path $nativeDir 'dlss\include'
$dlssLibSrc = Join-Path $nativeDir 'dlss\lib\nvsdk_ngx_d.lib'
$dlssFlags = ''
$dlssLibs = ''
if (!$SkipDLSS) {
    Copy-Item -LiteralPath $dlssIncSrc -Destination (Join-Path $build 'dlss_inc') -Recurse -Force
    Copy-Item -LiteralPath $dlssLibSrc -Destination (Join-Path $build 'nvsdk_ngx_d.lib') -Force
    $dlssFlags = ' /DREATOON_HAS_DLSS=1 /I"dlss_inc"'
    $dlssLibs = ' nvsdk_ngx_d.lib ole32.lib advapi32.lib user32.lib'
}
$vcvars='C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat'
if (-not (Test-Path $vcvars)) {
    $vswhere = 'C:\Program Files (x86)\Microsoft Visual Studio\Installer\vswhere.exe'
    if (Test-Path $vswhere) {
        try {
            $vsPath = (& $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath 2>$null | Select-Object -First 1)
            if ($vsPath) {
                $cand = Join-Path $vsPath 'VC\Auxiliary\Build\vcvars64.bat'
                if (Test-Path $cand) { $vcvars = $cand }
            }
        } catch {}
    }
}
if (-not (Test-Path $vcvars)) {
    foreach ($cand in @(
        'C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat',
        'C:\Program Files\Microsoft Visual Studio\2022\Professional\VC\Auxiliary\Build\vcvars64.bat',
        'C:\Program Files\Microsoft Visual Studio\2022\Enterprise\VC\Auxiliary\Build\vcvars64.bat',
        'C:\Program Files\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat',
        'C:\Program Files (x86)\Microsoft Visual Studio\2019\BuildTools\VC\Auxiliary\Build\vcvars64.bat',
        'C:\Program Files (x86)\Microsoft Visual Studio\2019\Community\VC\Auxiliary\Build\vcvars64.bat'
    )) {
        if (Test-Path $cand) { $vcvars = $cand; break }
    }
}
if (-not (Test-Path $vcvars)) {
    throw "Visual Studio C++ x64 build tools (vcvars64.bat) not found. Install Visual Studio 2022 Build Tools with 'Desktop development with C++'."
}
$lines=@(
    '@echo off',
    'call "%REAPENCIL_VCVARS%" >nul || exit /b 1',
    ('cl /nologo /utf-8 /LD /O2 /MD /EHsc /std:c++17 /DNT_PLUGIN /DREQUIRE_IOSTREAM'+$dlssFlags+' /I"%REAPENCIL_MAYA%\include" /I"%REAPENCIL_XESS%\inc" /I"%REAPENCIL_NATIVE%" viewport_preview_toon.cpp rtx_engine.cpp "%REAPENCIL_NATIVE%\fsr_backend.cpp" "%REAPENCIL_NATIVE%\xess_upscaler.cpp" /link /OUT:"%REAPENCIL_OUTPUT%" /LIBPATH:"%REAPENCIL_MAYA%\lib" Foundation.lib OpenMaya.lib OpenMayaUI.lib OpenMayaRender.lib OpenMayaFX.lib OpenMayaAnim.lib OpenGL32.lib user32.lib d3d12.lib'+$dlssLibs+' /EXPORT:initializePlugin /EXPORT:uninitializePlugin'),
    'if errorlevel 1 exit /b 1',
    'rc /nologo /fo live_viewer.res live_viewer.rc || exit /b 1',
    ('cl /nologo /utf-8 /O2 /MD /EHsc /std:c++17 /I"%REAPENCIL_NATIVE%" "%REAPENCIL_NATIVE%\live_viewer.cpp" rtx_engine.obj fsr_backend.obj xess_upscaler.obj live_viewer.res /link /SUBSYSTEM:WINDOWS /OUT:ReaPencilViewer.exe d3d12.lib dxgi.lib d3dcompiler.lib user32.lib shell32.lib gdi32.lib comdlg32.lib ole32.lib windowscodecs.lib mfplat.lib mfreadwrite.lib mfuuid.lib'+$dlssLibs),
    'exit /b %errorlevel%'
)
[IO.File]::WriteAllLines((Join-Path $build 'build.cmd'),$lines,[Text.Encoding]::ASCII)
# Windows passes the environment as Unicode even when the batch file is ASCII.
$compiler = New-Object System.Diagnostics.ProcessStartInfo
$compiler.FileName = $env:ComSpec
$compiler.Arguments = '/d /c build.cmd'
$compiler.UseShellExecute = $false
$compiler.WorkingDirectory = $build
$compiler.EnvironmentVariables['REAPENCIL_VCVARS'] = $vcvars
$compiler.EnvironmentVariables['REAPENCIL_MAYA'] = $MayaRoot
$compiler.EnvironmentVariables['REAPENCIL_XESS'] = $xessSdk
$compiler.EnvironmentVariables['REAPENCIL_NATIVE'] = $nativeDir
$compiler.EnvironmentVariables['REAPENCIL_OUTPUT'] = $OutputName
$process = [System.Diagnostics.Process]::Start($compiler)
try {
    $process.WaitForExit()
    if ($process.ExitCode -ne 0) { throw 'ReaPencilToon native build failed' }
} finally {
    $process.Dispose()
}
$destination=Join-Path $root 'plug-ins\2025'
New-Item -ItemType Directory -Path $destination -Force | Out-Null
Copy-Item -LiteralPath (Join-Path $build $OutputName) -Destination (Join-Path $destination $OutputName)
Copy-Item -LiteralPath (Join-Path $xessSdk 'bin\libxess.dll') -Destination $destination
Write-Output ("Built: " + (Join-Path $destination $OutputName))

Copy-Item -LiteralPath (Join-Path $build 'ReaPencilViewer.exe') -Destination $destination
