# 完整 Windows 发布构建：sidecar → 前端 → Tauri bundle
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent

& (Join-Path $PSScriptRoot "build_backend.ps1")
& (Join-Path $PSScriptRoot "build_frontend.ps1")

# PyInstaller 使用 onedir，sidecar 与 _internal 运行目录必须一起分发。
$backendExe = Join-Path $root "backend\dist\dramatools-backend\dramatools-backend.exe"
if (-not (Test-Path $backendExe)) {
  throw "后端 sidecar 不存在：$backendExe（请检查 PyInstaller onedir 构建是否成功）"
}
if ((Get-Item $backendExe).Length -lt 1MB -or -not (Test-Path (Join-Path (Join-Path (Split-Path $backendExe) "_internal") "python312.dll"))) {
  throw "后端 sidecar 或运行库缺失：$backendExe"
}

$targetTriple = "x86_64-pc-windows-msvc"
$binDir = Join-Path $root "src-tauri\binaries"
New-Item -ItemType Directory -Force -Path $binDir | Out-Null
$sidecar = Join-Path $binDir "dramatools-backend-$targetTriple.exe"
Copy-Item $backendExe $sidecar -Force
$runtimeDir = Join-Path $binDir "_internal"
if (Test-Path $runtimeDir) { Remove-Item $runtimeDir -Recurse -Force }
New-Item -ItemType Directory -Force -Path $runtimeDir | Out-Null
Copy-Item (Join-Path (Join-Path (Split-Path $backendExe) "_internal") "*") $runtimeDir -Recurse -Force
if (-not (Test-Path $sidecar)) {
  throw "sidecar 复制失败：$sidecar"
}

# 使用前端本地 @tauri-apps/cli，避免依赖未安装的 cargo-tauri。
$tauriCli = Join-Path $root "frontend\node_modules\.bin\tauri.cmd"
if (-not (Test-Path $tauriCli)) {
  throw "缺少 Tauri CLI：$tauriCli（先在 frontend 执行 pnpm install）"
}

Set-Location (Join-Path $root "src-tauri")
# 本地构建默认不生成 updater 产物，避免没有 TAURI_SIGNING_* 私钥时失败；
# CI 发布通过 tauri.updater.conf.json 开启 createUpdaterArtifacts。
# 配置了代码签名证书时才启用 signCommand，未配置则产出未签名安装包。
$tauriArgs = @("build")
if ($env:PFX_B64 -and $env:PFX_PASS) {
  $tauriArgs += @("--config", "tauri.signing.conf.json")
}
& $tauriCli @tauriArgs
if ($LASTEXITCODE -ne 0) {
  throw "Tauri build 失败，退出码 $LASTEXITCODE"
}

$installer = Get-ChildItem (Join-Path $root "src-tauri\target\release\bundle\nsis\*.exe") -ErrorAction SilentlyContinue |
  Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $installer) {
  throw "Tauri build 结束但没有生成 NSIS 安装包"
}
Write-Host "installer: $($installer.FullName)"
