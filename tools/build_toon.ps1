param(
    [string]$MayaRoot='C:\Program Files\Autodesk\Maya2025',
    [string]$OutputName='reaPencilToon.mll'
)
$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
$nativeDir=Join-Path $root 'native'
$build=Join-Path $env:TEMP ('ReaPencilToonBuild_'+[guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $build | Out-Null
Copy-Item -LiteralPath (Join-Path $nativeDir 'viewport_preview_toon.cpp') -Destination (Join-Path $build 'viewport_preview_toon.cpp')
$vcvars='C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat'
$lines=@(
    '@echo off',
    ('call "'+$vcvars+'" >nul'),
    ('cl /nologo /LD /O2 /MD /EHsc /std:c++17 /DNT_PLUGIN /DREQUIRE_IOSTREAM /I"'+$MayaRoot+'\include" viewport_preview_toon.cpp /link /OUT:'+$OutputName+' /LIBPATH:"'+$MayaRoot+'\lib" Foundation.lib OpenMaya.lib OpenMayaUI.lib OpenMayaRender.lib OpenGL32.lib /EXPORT:initializePlugin /EXPORT:uninitializePlugin'),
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
