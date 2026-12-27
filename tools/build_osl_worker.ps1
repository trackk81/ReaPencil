param([string]$ArnoldRoot='C:\Program Files\Autodesk\Arnold\maya2025')
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (-not (Get-Command cl.exe -ErrorAction SilentlyContinue)) {
    $vs = & "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe" -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
    if (-not $vs) { throw 'Visual Studio C++ x64 tools required' }
    & "$vs\Common7\Tools\Launch-VsDevShell.ps1" -Arch amd64 -HostArch amd64 -SkipAutomaticLocation
}
$temp = New-TemporaryFile
try {
    & cl.exe /nologo /EHsc /std:c++17 /O2 /MD /utf-8 "/I$ArnoldRoot\include\arnold" "/Fo$($temp.FullName)" "/Fe$root\plug-ins\2025\ReaPencilOsl.exe" "$root\native\osl_worker.cpp" "$ArnoldRoot\lib\ai.lib"
    if ($LASTEXITCODE) {throw 'ReaPencil OSL worker build failed'}
} finally {
    Remove-Item -LiteralPath $temp.FullName -ErrorAction SilentlyContinue
}
