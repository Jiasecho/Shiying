$ErrorActionPreference = 'Stop'
$projectRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$cachePath = Join-Path $projectRoot '.tmp\ffmpeg-setup'
$toolsPath = Join-Path $projectRoot 'tools'
$version = '9.0.2'
$archiveName = "ffmpeg-$version-essentials_build.zip"
$archiveUrl = "https://www.gyan.dev/ffmpeg/builds/packages/$archiveName"
$archivePath = Join-Path $cachePath $archiveName
New-Item -ItemType Directory -Force -Path $cachePath, $toolsPath | Out-Null

Write-Output "Downloading FFmpeg $version from gyan.dev..."
Invoke-WebRequest -Uri $archiveUrl -OutFile $archivePath
$checksumText = (Invoke-WebRequest -Uri "$archiveUrl.sha256").Content
$checksum = [regex]::Match([string]$checksumText, '[a-fA-F0-9]{64}').Value
if (-not $checksum) { throw 'The upstream checksum was not valid.' }
if ((Get-FileHash -LiteralPath $archivePath -Algorithm SHA256).Hash -ne $checksum) {
    throw 'FFmpeg checksum mismatch. No tools have been replaced.'
}

$extractPath = Join-Path $cachePath 'extracted'
Expand-Archive -LiteralPath $archivePath -DestinationPath $extractPath -Force
$buildRoot = Join-Path $extractPath "ffmpeg-$version-essentials_build"
foreach ($name in @('ffmpeg.exe', 'ffprobe.exe')) {
    $binaryPath = Join-Path $buildRoot "bin\$name"
    if (-not (Test-Path -LiteralPath $binaryPath -PathType Leaf)) { throw "Missing $name in the official archive." }
    Copy-Item -LiteralPath $binaryPath -Destination (Join-Path $toolsPath $name) -Force
}
Copy-Item -LiteralPath (Join-Path $buildRoot 'LICENSE') -Destination (Join-Path $toolsPath 'FFmpeg-LICENSE.txt') -Force
Copy-Item -LiteralPath (Join-Path $buildRoot 'README.txt') -Destination (Join-Path $toolsPath 'FFmpeg-README.txt') -Force
Write-Output 'FFmpeg and ffprobe are ready. Upstream license and build notes have been preserved.'
