param(
    [string]$MayaRoot='C:\Program Files\Autodesk\Maya2025',
    [string]$OutputName='reaPencilToon.mll'
)
$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
$nativeDir=Join-Path $root 'native'
$shaderDir=Join-Path $root 'scripts\reatoon\shaders'

# Compile DXR 1.1 HLSL shaders -> DXIL if dxc.exe is available
$dxc = Get-ChildItem 'C:\Program Files (x86)\Windows Kits\10\bin' -Recurse -Filter 'dxc.exe' -ErrorAction SilentlyContinue |
    Where-Object { $_.FullName -like '*\x64\dxc.exe' } |
    Sort-Object FullName -Descending |
    Select-Object -First 1 -ExpandProperty FullName
if ($dxc -and (Test-Path (Join-Path $shaderDir 'rtx_pathtracer.hlsl'))) {
    Push-Location $shaderDir
    try {
        & $dxc -T cs_6_5 -E main -O3 -Fo rtx_pathtracer.dxil rtx_pathtracer.hlsl
        if ($LASTEXITCODE -ne 0) { throw 'DXC failed on rtx_pathtracer.hlsl' }
        & $dxc -T cs_6_5 -E main -O3 -Fo rtx_denoise.dxil rtx_denoise.hlsl
        if ($LASTEXITCODE -ne 0) { throw 'DXC failed on rtx_denoise.hlsl' }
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
$dlssIncSrc = Join-Path $nativeDir 'dlss\include'
$dlssLibSrc = Join-Path $nativeDir 'dlss\lib\nvsdk_ngx_d.lib'
$dlssFlags = ''
$dlssLibs = ''
if ((Test-Path $dlssIncSrc) -and (Test-Path $dlssLibSrc)) {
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
    ('call "'+$vcvars+'" >nul'),
    ('cl /nologo /utf-8 /LD /O2 /MD /EHsc /std:c++17 /DNT_PLUGIN /DREQUIRE_IOSTREAM'+$dlssFlags+' /I"'+$MayaRoot+'\include" viewport_preview_toon.cpp rtx_engine.cpp /link /OUT:'+$OutputName+' /LIBPATH:"'+$MayaRoot+'\lib" Foundation.lib OpenMaya.lib OpenMayaUI.lib OpenMayaRender.lib OpenMayaFX.lib OpenMayaAnim.lib OpenGL32.lib user32.lib'+$dlssLibs+' /EXPORT:initializePlugin /EXPORT:uninitializePlugin'),
    'exit /b %errorlevel%'
)
[IO.File]::WriteAllLines((Join-Path $build 'build.cmd'),$lines,[Text.Encoding]::ASCII)
Push-Location $build
try {
    & cmd.exe /c build.cmd
    if($LASTEXITCODE -ne 0){ throw 'ReaPencilToon native build failed' }
} finally {
    Pop-Location
}
$destination=Join-Path $root 'plug-ins\2025'
New-Item -ItemType Directory -Path $destination -Force | Out-Null
Copy-Item -LiteralPath (Join-Path $build $OutputName) -Destination (Join-Path $destination $OutputName)
Write-Output ("Built: " + (Join-Path $destination $OutputName))
