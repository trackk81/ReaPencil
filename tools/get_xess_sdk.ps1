# Returns the local SDK root. This only stages Intel's SR headers, runtime
# and license in the developer cache. It does not modify the Maya installation.
param([string]$CacheDirectory = (Join-Path $env:LOCALAPPDATA 'ReaPencil-SDKs'))
$ErrorActionPreference = 'Stop'
$version = '3.0.2'
$sdk = Join-Path $CacheDirectory "XeSS_$version"
$archive = Join-Path $CacheDirectory "XeSS_SDK_$version.zip"
$url = "https://github.com/intel/xess/releases/download/v$version/XeSS_SDK_$version.zip"
$zipHash = '88B8A373F30E33F3558A77A93E634F11B8132FC3047EA1A8EDEEAD32B8471990'
$hashes = @{
    'LICENSE.txt' = '784BE42C39A4A4D03CF85D88E15E59D75828FCA773CE45B8DBFFFBD7EAF208DF'
    'inc/xess/xess.h' = '98DC435F5AED252D83A161FC1F86223F20C67EB863214FE3B5CB215A3F6E3319'
    'inc/xess/xess_d3d12.h' = 'A582A60C3E39EE6FD6AA4871E23082CFB5EC510F98A19FC04ACF7A7EDB2F6B6C'
    'bin/libxess.dll' = '251659DD84A3E84DE67C886A4186E01F3ECA49B00641906FE38BB6B807E5D5B7'
}
$missing = @($hashes.Keys | Where-Object {
    $file = Join-Path $sdk $_
    !(Test-Path -LiteralPath $file -PathType Leaf) -or (Get-FileHash -LiteralPath $file).Hash -ne $hashes[$_]
})
if ($missing.Count) {
    [IO.Directory]::CreateDirectory($CacheDirectory) | Out-Null
    if (!(Test-Path -LiteralPath $archive) -or (Get-FileHash -LiteralPath $archive).Hash -ne $zipHash) {
        $download = Join-Path $CacheDirectory ([guid]::NewGuid().ToString() + '.zip')
        try {
            Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $download
            if ((Get-FileHash -LiteralPath $download).Hash -ne $zipHash) { throw 'Intel XeSS SDK archive hash mismatch' }
            Move-Item -LiteralPath $download -Destination $archive -Force
        } finally {
            if (Test-Path -LiteralPath $download) { Remove-Item -LiteralPath $download }
        }
    }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::OpenRead($archive)
    try {
        foreach ($relative in $missing) {
            $file = Join-Path $sdk $relative
            [IO.Directory]::CreateDirectory((Split-Path -Parent $file)) | Out-Null
            [IO.Compression.ZipFileExtensions]::ExtractToFile($zip.GetEntry($relative), $file, $true)
            if ((Get-FileHash -LiteralPath $file).Hash -ne $hashes[$relative]) { throw "Intel SDK hash mismatch: $relative" }
        }
    } finally { $zip.Dispose() }
}
(Resolve-Path -LiteralPath $sdk).Path
