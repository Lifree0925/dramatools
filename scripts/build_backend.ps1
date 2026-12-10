# 构建 Python sidecar（Windows runner 上执行）
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..\backend")

# Windows ffmpeg 及其运行时 DLL 随 sidecar 分发，用户机器无需预装。
# 已存在则复用：CI 可能已由 workflow 的下载步骤提前落盘，本地重复执行也不重复下载。
$ffmpegDir = Join-Path (Get-Location) "binaries\win"
$ffmpegExe = Join-Path $ffmpegDir "ffmpeg.exe"
if (-not (Test-Path $ffmpegExe)) {
  $ProgressPreference = "SilentlyContinue"
  $tempRoot = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [System.IO.Path]::GetTempPath() }
  $zip = Join-Path $tempRoot ("ffmpeg-win64-" + [guid]::NewGuid().ToString("N") + ".zip")
  $extractDir = Join-Path $tempRoot ("ffmpeg-win64-" + [guid]::NewGuid().ToString("N"))
  try {
    Invoke-WebRequest -Uri "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip" -OutFile $zip
    Expand-Archive -Path $zip -DestinationPath $extractDir -Force
    $candidate = Get-ChildItem -Path $extractDir -Recurse -Filter "ffmpeg.exe" | Select-Object -First 1
    if (-not $candidate) {
      throw "下载包内未找到 ffmpeg.exe：$zip"
    }
    New-Item -ItemType Directory -Force -Path $ffmpegDir | Out-Null
    Copy-Item $candidate.FullName $ffmpegExe -Force
    Get-ChildItem -Path $candidate.DirectoryName -Filter "*.dll" -File |
      Copy-Item -Destination $ffmpegDir -Force
  } finally {
    Remove-Item -LiteralPath $zip, $extractDir -Recurse -Force -ErrorAction SilentlyContinue
  }
}
if (-not (Test-Path $ffmpegExe)) {
  throw "Windows ffmpeg 缺失：$ffmpegExe"
}
Write-Host "ffmpeg ready: $ffmpegExe ($((Get-Item $ffmpegExe).Length) bytes)"
Write-Host "ffmpeg runtime DLLs: $((Get-ChildItem -Path $ffmpegDir -Filter '*.dll' -File | Measure-Object).Count)"

python -m venv .venv-build
& .venv-build\Scripts\python.exe -m pip install --upgrade pip
& .venv-build\Scripts\python.exe -m pip install .
& .venv-build\Scripts\python.exe -m pip install pyinstaller
& .venv-build\Scripts\pyinstaller.exe --noconfirm --clean --distpath dist pyinstaller.spec

$builtExe = Join-Path (Get-Location) "dist\dramatools-backend\dramatools-backend.exe"
if (-not (Test-Path $builtExe)) {
  throw "PyInstaller 未生成 onedir sidecar：$builtExe"
}
$size = (Get-Item $builtExe).Length
if ($size -lt 1MB -or -not (Test-Path (Join-Path (Join-Path (Split-Path $builtExe) "_internal") "python312.dll"))) {
  throw "PyInstaller sidecar 体积异常（$size bytes）：$builtExe"
}
Write-Host "sidecar built: $builtExe ($size bytes; runtime files stay in _internal)"
