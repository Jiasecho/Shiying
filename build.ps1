$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$pythonExe = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw 'Create .venv with Python 3.12 and install requirements.txt first.'
}
New-Item -ItemType Directory -Force '.tmp' | Out-Null
$env:TEMP = Join-Path $PSScriptRoot '.tmp'
$env:TMP = $env:TEMP
& $pythonExe -m PyInstaller --noconfirm --distpath '.release' --workpath '.build' Shiying.spec
if ($LASTEXITCODE -ne 0) { throw 'Build failed.' }
Copy-Item -LiteralPath '.release\Shiying\Shiying.exe' -Destination '拾影.exe' -Force
New-Item -ItemType Directory -Force '_internal' | Out-Null
Copy-Item -Path '.release\Shiying\_internal\*' -Destination '_internal' -Recurse -Force
Write-Output 'Build complete: 拾影.exe'
