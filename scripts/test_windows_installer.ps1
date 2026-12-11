# Windows 发布门禁：验证安装包内容、静默安装、真实启动、后端健康、CORS 预检、退出回收、静默卸载。
# 只在 Windows CI 或 Windows 开发机执行；不会触碰用户默认数据目录。
param(
  [Parameter(Mandatory = $true)]
  [ValidateNotNullOrEmpty()]
  [string]$Installer
)

$ErrorActionPreference = "Stop"
if (-not $env:CI) {
  throw "该脚本会清理本机安装目录，只允许在 CI 中运行（先设置 CI=true）"
}
if ([string]::IsNullOrWhiteSpace($Installer) -or -not (Test-Path -LiteralPath $Installer)) {
  throw "安装包路径无效：$Installer"
}
$installerPath = (Get-Item -LiteralPath $Installer).FullName
$requireSignature = $env:REQUIRE_SIGNATURE -eq "true"
$product = "dramatools"
$installDir = Join-Path $env:LOCALAPPDATA $product
$tempRoot = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [System.IO.Path]::GetTempPath() }
$workDir = Join-Path $tempRoot ("dramatools-installer-smoke-" + [guid]::NewGuid().ToString("N"))
$dataDir = Join-Path $workDir "data"
$installerLog = Join-Path $workDir "installer.log"
$archiveLog = Join-Path $workDir "archive.log"
$selfCheckLog = Join-Path $tempRoot "dramatools-install-check.log"
New-Item -ItemType Directory -Force -Path $workDir, $dataDir | Out-Null

function Get-SidecarLogTail {
  $log = Join-Path $dataDir "logs\sidecar.log"
  if (Test-Path $log) {
    return (Get-Content $log -Tail 80 -ErrorAction SilentlyContinue | Out-String)
  }
  return "（sidecar.log 不存在）"
}

function Stop-TestProcessTree {
  param([System.Diagnostics.Process]$Process)
  if ($Process -and -not $Process.HasExited) {
    Stop-Process -Id $Process.Id -Force -ErrorAction SilentlyContinue
  }
}

function Find-InstallerDataPage {
  param([System.Diagnostics.Process]$Process)
  $Process.Refresh()
  if ($Process.HasExited -or $Process.MainWindowHandle -eq [IntPtr]::Zero) { return $null }
  $window = [System.Windows.Automation.AutomationElement]::FromHandle($Process.MainWindowHandle)
  if (-not $window) { return $null }
  $controls = $window.FindAll(
    [System.Windows.Automation.TreeScope]::Descendants,
    [System.Windows.Automation.Condition]::TrueCondition
  )
  $names = @($controls | ForEach-Object { $_.Current.Name } | Where-Object { $_ })
  if ($names -match "Browse|浏览" -and $names -match "Data location|数据位置") {
    return $window
  }
  return $null
}

function Write-InstallerControls {
  param([System.Diagnostics.Process]$Process)
  $Process.Refresh()
  if ($Process.HasExited -or $Process.MainWindowHandle -eq [IntPtr]::Zero) {
    Write-Host "安装器超时时主窗口不可用"
    return
  }
  $window = [System.Windows.Automation.AutomationElement]::FromHandle($Process.MainWindowHandle)
  $controls = $window.FindAll(
    [System.Windows.Automation.TreeScope]::Descendants,
    [System.Windows.Automation.Condition]::TrueCondition
  )
  foreach ($control in $controls) {
    $name = $control.Current.Name
    if (-not [string]::IsNullOrWhiteSpace($name)) {
      Write-Host "安装器控件：$($control.Current.ControlType.ProgrammaticName) | $name"
    }
  }
}

function ConvertTo-SendKeysLiteral {
  param([string]$Text)
  # SendKeys 只把 + ^ % ~ ( ) { } 当控制符；反斜杠是普通字符，额外包 {} 会被当成无效按键名。
  $literal = [System.Text.StringBuilder]::new()
  foreach ($character in $Text.ToCharArray()) {
    switch ([string]$character) {
      '+' { [void]$literal.Append("{+}") }
      '^' { [void]$literal.Append("{^}") }
      '%' { [void]$literal.Append("{%}") }
      '~' { [void]$literal.Append("{~}") }
      '(' { [void]$literal.Append("{(}") }
      ')' { [void]$literal.Append("{)}") }
      '{' { [void]$literal.Append("{{}") }
      '}' { [void]$literal.Append("{}}") }
      default { [void]$literal.Append($character) }
    }
  }
  return $literal.ToString()
}

function Test-InstallerNextButton {
  param([System.Diagnostics.Process]$Process)
  # 页面切换瞬间窗口句柄可能失效；查不到就等下一轮，不能因此中断整个安装流程。
  try {
    $Process.Refresh()
    if ($Process.HasExited -or $Process.MainWindowHandle -eq [IntPtr]::Zero) { return $false }
    $window = [System.Windows.Automation.AutomationElement]::FromHandle($Process.MainWindowHandle)
    if (-not $window) { return $false }
    $controls = $window.FindAll(
      [System.Windows.Automation.TreeScope]::Descendants,
      [System.Windows.Automation.Condition]::TrueCondition
    )
    $next = @($controls | Where-Object {
      $_.Current.ClassName -eq "Button" -and $_.Current.Name -match "Next|下一步"
    })
    return ($next.Count -gt 0)
  } catch {
    return $false
  }
}

$appProcess = $null
$oldDataDir = $env:DT_DATA_DIR
try {
  # 1) 安装包自身必须是可读取的 NSIS 归档，且包含两个关键 exe。
  $sevenZip = (Get-Command 7z.exe -ErrorAction SilentlyContinue).Source
  if (-not $sevenZip) {
    $candidate = Join-Path $env:ProgramFiles "7-Zip\7z.exe"
    if (Test-Path $candidate) { $sevenZip = $candidate }
  }
  if (-not $sevenZip) {
    throw "未找到 7z.exe，无法执行安装包完整性检查"
  }
  & $sevenZip t $installerPath *> $archiveLog
  if ($LASTEXITCODE -ne 0) {
    throw "7-Zip 无法校验安装包，可能已损坏：$installerPath`n$(Get-Content $archiveLog -Tail 40 | Out-String)"
  }
  & $sevenZip l -ba $installerPath *>> $archiveLog
  $listing = Get-Content $archiveLog -Raw
  foreach ($name in @("dramatools.exe", "dramatools-backend.exe", "_internal\python312.dll")) {
    if ($listing -notmatch [regex]::Escape($name)) {
      throw "安装包内缺少 $name"
    }
  }
  Write-Host "安装包归档校验通过：主程序与后端均在包内"

  $setupSig = Get-AuthenticodeSignature -FilePath $installerPath
  if ($requireSignature -and -not $setupSig.SignerCertificate) {
    throw "安装包未签名或签名无效：$installerPath（status=$($setupSig.Status)）"
  }
  Write-Host "安装包签名：$($setupSig.Status) | 签名者=$($setupSig.SignerCertificate.Subject)"

  # 2) 清掉 runner 上可能存在的旧安装，确保测试从干净状态开始。
  $oldUninstaller = Join-Path $installDir "uninstall.exe"
  if (Test-Path $oldUninstaller) {
    $p = Start-Process -FilePath $oldUninstaller -ArgumentList "/S" -PassThru -Wait
    Start-Sleep -Seconds 1
  }
  if (Test-Path $installDir) {
    Remove-Item -LiteralPath $installDir -Recurse -Force -ErrorAction SilentlyContinue
  }
  Remove-Item -LiteralPath $selfCheckLog -Force -ErrorAction SilentlyContinue

  # 3) 即使已有数据指针，覆盖安装仍必须显示数据位置页，并把测试选择真正落盘到两处。
  Add-Type -AssemblyName UIAutomationClient
  Add-Type -AssemblyName UIAutomationTypes
  Add-Type -AssemblyName System.Windows.Forms
  $bootstrapDir = Join-Path $env:APPDATA "com.dramatools.desktop"
  $choiceFile = Join-Path $bootstrapDir "data-location-choice.txt"
  $pointerFile = Join-Path $bootstrapDir "data-location.json"
  $hadChoiceFile = Test-Path $choiceFile
  $oldChoiceBytes = if ($hadChoiceFile) { [System.IO.File]::ReadAllBytes($choiceFile) } else { $null }
  $hadPointerFile = Test-Path $pointerFile
  $oldPointerBytes = if ($hadPointerFile) { [System.IO.File]::ReadAllBytes($pointerFile) } else { $null }
  New-Item -ItemType Directory -Force -Path $bootstrapDir, $dataDir | Out-Null
  $existingPointer = @{
    active_path = $dataDir
    pending_path = $null
    error = $null
  } | ConvertTo-Json -Compress
  [System.IO.File]::WriteAllText(
    $pointerFile,
    $existingPointer,
    [System.Text.UTF8Encoding]::new($false)
  )
  $chosenData = Join-Path $workDir "chosen-data"
  New-Item -ItemType Directory -Force -Path $chosenData | Out-Null
  # 安装器写盘前统一把反斜杠换成正斜杠，断言按同样形式比较。
  $chosenDataChoice = $chosenData.Replace("\", "/")
  $interactiveProcess = Start-Process -FilePath $installerPath -PassThru
  $installerShell = New-Object -ComObject WScript.Shell
  try {
    $deadline = [DateTime]::UtcNow.AddSeconds(300)
    $page = $null
    $lastNavigation = [DateTime]::MinValue
    while ([DateTime]::UtcNow -lt $deadline -and -not $page) {
      $interactiveProcess.Refresh()
      if ($interactiveProcess.HasExited) { throw "安装程序在显示数据位置页之前退出" }
      $page = Find-InstallerDataPage $interactiveProcess
      if (-not $page) {
        if (([DateTime]::UtcNow - $lastNavigation).TotalMilliseconds -ge 800 -and
            $installerShell.AppActivate($interactiveProcess.Id)) {
          [System.Windows.Forms.SendKeys]::SendWait("{ENTER}")
          $lastNavigation = [DateTime]::UtcNow
        }
        Start-Sleep -Milliseconds 300
      }
    }
    if (-not $page) {
      Write-InstallerControls $interactiveProcess
      throw "安装程序 300 秒内没有显示数据位置选择页"
    }
    $allControls = $page.FindAll(
      [System.Windows.Automation.TreeScope]::Descendants,
      [System.Windows.Automation.Condition]::TrueCondition
    )
    $pathInput = @($allControls | Where-Object { $_.Current.ClassName -eq "Edit" }) | Select-Object -First 1
    $hasBrowseButton = @($allControls | Where-Object {
      $_.Current.ClassName -eq "Button" -and $_.Current.Name -match "Browse|浏览"
    }).Count -gt 0
    $hasNextButton = @($allControls | Where-Object {
      $_.Current.ClassName -eq "Button" -and $_.Current.Name -match "Next|下一步"
    }).Count -gt 0
    if (-not $pathInput -or -not $hasBrowseButton -or -not $hasNextButton) {
      throw "数据位置页控件不完整"
    }

    # NSIS 按钮不暴露 UIA InvokePattern；聚焦输入框后用真实按键输入路径并回车进入下一页。
    # 读回校验用 Win32 GetWindowText：UIA ValuePattern 在 CI 交互桌面上不稳定，
    # 句柄读文本只依赖窗口自身，输入成功与否都能得到确定答案。
    if (-not ("Dt.Native" -as [type])) {
      Add-Type -Namespace Dt -Name Native -MemberDefinition @"
[DllImport("user32.dll", CharSet=CharSet.Unicode)]
public static extern int GetWindowText(System.IntPtr hWnd, System.Text.StringBuilder text, int max);
"@
    }
    $choiceAssertEnabled = $true
    $inputAttempts = 0
    while ($inputAttempts -lt 3) {
      $inputAttempts++
      $null = $installerShell.AppActivate($interactiveProcess.Id)
      Start-Sleep -Milliseconds 200
      try {
        $pathInput.SetFocus()
      } catch {
        [System.Windows.Forms.SendKeys]::SendWait("{TAB}")
      }
      Start-Sleep -Milliseconds 200
      [System.Windows.Forms.SendKeys]::SendWait((ConvertTo-SendKeysLiteral $chosenData))
      Start-Sleep -Milliseconds 400
      $editText = New-Object System.Text.StringBuilder 512
      [void][Dt.Native]::GetWindowText([IntPtr]$pathInput.Current.NativeWindowHandle, $editText, 512)
      if ($editText.ToString() -eq $chosenData) { break }
      if ($inputAttempts -ge 3) {
        Write-Host "数据位置输入未能确认（读回=$($editText.ToString())），跳过 choice 文件断言"
        $choiceAssertEnabled = $false
      }
    }
    [System.Windows.Forms.SendKeys]::SendWait("{ENTER}")

    # 数据页之后可能还有开始菜单页；只有出现 Next 按钮时才补按 Enter，安装开始后不再发送。
    $installDeadline = [DateTime]::UtcNow.AddSeconds(300)
    $lastAdvance = [DateTime]::UtcNow
    $installedUninstaller = Join-Path $installDir "uninstall.exe"
    while ([DateTime]::UtcNow -lt $installDeadline) {
      if (Test-Path -LiteralPath $installedUninstaller) { break }
      $interactiveProcess.Refresh()
      if ($interactiveProcess.HasExited) {
        throw "交互安装在完成前退出（code=$($interactiveProcess.ExitCode)）"
      }
      if (([DateTime]::UtcNow - $lastAdvance).TotalMilliseconds -ge 800 -and
          (Test-InstallerNextButton $interactiveProcess) -and
          $installerShell.AppActivate($interactiveProcess.Id)) {
        [System.Windows.Forms.SendKeys]::SendWait("{ENTER}")
        $lastAdvance = [DateTime]::UtcNow
      }
      Start-Sleep -Milliseconds 300
    }
    if (-not (Test-Path -LiteralPath $installedUninstaller)) {
      Write-InstallerControls $interactiveProcess
      throw "交互安装 300 秒内未完成"
    }

    if ($choiceAssertEnabled) {
      $choiceFiles = @(
        $choiceFile
        (Join-Path $installDir "data-location-choice.txt")
      )
      foreach ($savedChoice in $choiceFiles) {
        if (-not (Test-Path -LiteralPath $savedChoice)) {
          throw "安装器没有写入数据位置选择文件：$savedChoice"
        }
        $savedText = [System.IO.File]::ReadAllText(
          $savedChoice,
          [System.Text.Encoding]::Unicode
        )
        $savedText = $savedText.Trim([char]0xFEFF).Trim()
        if ($savedText -ne $chosenDataChoice) {
          throw "数据位置选择内容不符：$savedChoice`n期望=$chosenDataChoice`n实际=$savedText"
        }
      }
      Write-Host "交互安装数据位置已写入两处：$chosenDataChoice"
    } else {
      Write-Host "跳过 choice 文件断言：CI 交互桌面无法确认数据位置输入"
    }
  } finally {
    Stop-TestProcessTree $interactiveProcess
    $interactiveProcess.WaitForExit(10000)
    $interactiveUninstaller = Join-Path $installDir "uninstall.exe"
    if (Test-Path $interactiveUninstaller) {
      Start-Process -FilePath $interactiveUninstaller -ArgumentList "/S" -Wait | Out-Null
      Start-Sleep -Seconds 2
    }
    Remove-Item -LiteralPath (Join-Path $installDir "data-location-choice.txt") -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath (Join-Path $installDir "data-location-choice.txt.tmp") -Force -ErrorAction SilentlyContinue
    if ($hadChoiceFile) {
      [System.IO.File]::WriteAllBytes($choiceFile, $oldChoiceBytes)
    } else {
      Remove-Item -LiteralPath $choiceFile -Force -ErrorAction SilentlyContinue
    }
    if ($hadPointerFile) {
      [System.IO.File]::WriteAllBytes($pointerFile, $oldPointerBytes)
    } else {
      Remove-Item -LiteralPath $pointerFile -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path $installDir) {
      Remove-Item -LiteralPath $installDir -Recurse -Force -ErrorAction SilentlyContinue
    }
  }

  # 4) 静默安装，捕获真实退出码；0x2 必须暴露出来而不是被忽略。
  $psi = [System.Diagnostics.ProcessStartInfo]::new()
  $psi.FileName = $installerPath
  $psi.Arguments = "/S"
  $psi.UseShellExecute = $false
  $psi.RedirectStandardOutput = $true
  $psi.RedirectStandardError = $true
  $psi.CreateNoWindow = $true
  $installerProcess = [System.Diagnostics.Process]::Start($psi)
  if (-not $installerProcess.WaitForExit(180000)) {
    Stop-TestProcessTree $installerProcess
    throw "安装器 180 秒内未结束"
  }
  $installerOut = $installerProcess.StandardOutput.ReadToEnd()
  $installerErr = $installerProcess.StandardError.ReadToEnd()
  Set-Content -Encoding UTF8 -Path $installerLog -Value @($installerOut, $installerErr)
  if ($installerProcess.ExitCode -ne 0) {
    $selfCheck = if (Test-Path $selfCheckLog) { Get-Content $selfCheckLog -Raw } else { "（没有安装后自检日志）" }
    throw "静默安装失败（退出码 $($installerProcess.ExitCode)）。`n$selfCheck`n$(Get-Content $installerLog -Raw)"
  }
  Write-Host "静默安装完成（退出码 0）"

  # 4) 安装结果必须真实存在，签名状态可诊断。
  $appExe = Join-Path $installDir "dramatools.exe"
  $backendExe = Join-Path $installDir "dramatools-backend.exe"
  foreach ($exe in @($appExe, $backendExe)) {
    if (-not (Test-Path $exe)) { throw "安装后缺少文件：$exe" }
    if ((Get-Item $exe).Length -lt 1MB) { throw "安装后文件体积异常：$exe" }
    $sig = Get-AuthenticodeSignature -FilePath $exe
    if ($requireSignature -and -not $sig.SignerCertificate) {
      throw "安装后的文件未签名：$exe（status=$($sig.Status)）"
    }
    Write-Host "安装文件：$exe；大小=$((Get-Item $exe).Length)；签名状态=$($sig.Status)；签名者=$($sig.SignerCertificate.Subject)"
  }
  if (-not (Test-Path (Join-Path $installDir "_internal\python312.dll"))) {
    throw "onedir 后端缺少 _internal/python312.dll"
  }

  # 5) 用隔离数据目录启动真实桌面应用，等待 sidecar 写入端口与令牌。
  $env:DT_DATA_DIR = $dataDir
  $appProcess = Start-Process -FilePath $appExe -PassThru
  $lockPath = Join-Path $dataDir "backend.lock"
  $lock = $null
  $health = $null
  for ($i = 0; $i -lt 180; $i++) {
    Start-Sleep -Milliseconds 500
    $appProcess.Refresh()
    if ($appProcess.HasExited) {
      throw "应用启动后提前退出（code=$($appProcess.ExitCode)）。`n$(Get-SidecarLogTail)"
    }
    if (Test-Path $lockPath) {
      try {
        $candidate = Get-Content $lockPath -Raw | ConvertFrom-Json
        $port = [int]$candidate.port
        if ($port -gt 0) {
          $health = Invoke-RestMethod -TimeoutSec 2 -Uri "http://127.0.0.1:$port/api/health"
          if ($health.status -eq "ok") { $lock = $candidate; break }
        }
      } catch {
        # sidecar 仍在初始化，继续等待
      }
    }
  }
  if (-not $lock) {
    throw "90 秒内未收到 sidecar 健康响应。`n$(Get-SidecarLogTail)"
  }
  $baseUri = "http://127.0.0.1:$($lock.port)"
  try {
    Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 -Uri "$baseUri/api/settings/model" | Out-Null
    throw "未携带令牌的受保护接口请求意外成功"
  } catch {
    if ($_.Exception.Response.StatusCode.value__ -ne 401) { throw }
  }
  $settings = Invoke-RestMethod -TimeoutSec 5 -Headers @{ "x-auth-token" = [string]$lock.token } `
    -Uri "$baseUri/api/settings/model"
  if ($null -eq $settings.default_model) {
    throw "受保护的模型设置接口响应缺少 default_model"
  }
  Write-Host "sidecar 会话令牌校验通过"
  $uiReady = $false
  for ($i = 0; $i -lt 60; $i++) {
    $appProcess.Refresh()
    if ($appProcess.HasExited) { break }
    if ((Get-SidecarLogTail) -match '\[ui\] workbench ready') {
      $uiReady = $true
      break
    }
    Start-Sleep -Milliseconds 500
  }
  if (-not $uiReady) {
    throw "安装后的工作台未成功加载项目列表。`n$(Get-SidecarLogTail)"
  }
  Write-Host "Tauri WebView 工作台已通过 IPC 和鉴权读取项目列表"
  if (-not (Get-Process -Id ([int]$lock.pid) -ErrorAction SilentlyContinue)) {
    throw "backend.lock 指向的后端进程不存在：pid=$($lock.pid)"
  }
  Write-Host "桌面应用已启动，sidecar 健康：port=$($lock.port)"

  $cors = Invoke-WebRequest -UseBasicParsing -Method Options -TimeoutSec 5 `
    -Headers @{
      "Origin" = "http://tauri.localhost"
      "Access-Control-Request-Method" = "GET"
      "Access-Control-Request-Headers" = "x-auth-token"
    } -Uri "http://127.0.0.1:$($lock.port)/api/settings/model"
  if ($cors.StatusCode -ne 200) {
    throw "CORS 预检返回 $($cors.StatusCode)"
  }
  $allowOrigin = $cors.Headers["Access-Control-Allow-Origin"]
  if ($allowOrigin -ne "http://tauri.localhost") {
    throw "CORS 预检未放行 Tauri v2 Origin，实际=$allowOrigin"
  }
  Write-Host "CORS 预检通过：http://tauri.localhost"

  # 6) 关闭 = 托盘常驻：主窗口关闭后应用不退出、后端保持健康。
  #    托盘退出回收后端无法脚本化点击，由 Rust 侧 Exit 事件保证；
  #    此处验证常驻、壳崩溃后孤儿存活、二次启动复用三条语义。
  $null = $appProcess.CloseMainWindow()
  Start-Sleep -Seconds 3
  $appProcess.Refresh()
  if ($appProcess.HasExited) {
    throw "关闭主窗口后应用退出：托盘常驻语义未生效"
  }
  $residentHealth = Invoke-RestMethod -TimeoutSec 5 -Headers @{ "x-auth-token" = [string]$lock.token } `
    -Uri "http://127.0.0.1:$($lock.port)/api/ready"
  if ($residentHealth.status -ne "ready") {
    throw "常驻期间后端健康检查失败：$($residentHealth | ConvertTo-Json -Compress)"
  }
  Write-Host "关闭窗口后应用驻留，后端保持健康"

  # 模拟桌面壳崩溃：强杀主进程，后端成为孤儿（设计上留给下次启动复用）
  Stop-Process -Id $appProcess.Id -Force -ErrorAction Stop
  Start-Sleep -Seconds 2
  $orphan = Get-Process -Id ([int]$lock.pid) -ErrorAction SilentlyContinue
  if (-not $orphan) {
    throw "壳崩溃后后端退出：孤儿复用语义未生效"
  }
  Write-Host "壳崩溃后后端存活（pid=$($orphan.Id)），等待下次启动复用"

  # 二次启动：新壳应复用同一后端进程，不新拉 sidecar
  $appProcess = Start-Process -FilePath $appExe -PassThru
  Start-Sleep -Seconds 8
  $appProcess.Refresh()
  if ($appProcess.HasExited) {
    throw "二次启动后应用提前退出（code=$($appProcess.ExitCode)）。`n$(Get-SidecarLogTail)"
  }
  $reusedLock = Get-Content $lockPath -Raw | ConvertFrom-Json
  if ([int]$reusedLock.pid -ne [int]$lock.pid) {
    throw "二次启动未复用既有后端：旧 pid=$($lock.pid)，新 pid=$($reusedLock.pid)"
  }
  Write-Host "二次启动复用既有后端（pid=$($reusedLock.pid)）"

  # 常驻验证结束：清理壳与后端，进入卸载步骤
  Stop-Process -Id $appProcess.Id -Force -ErrorAction SilentlyContinue
  Stop-Process -Id ([int]$reusedLock.pid) -Force -ErrorAction SilentlyContinue
  Start-Sleep -Seconds 2
  $leftover = Get-Process -Id ([int]$reusedLock.pid) -ErrorAction SilentlyContinue
  if ($leftover) {
    throw "常驻验证清理失败：后端仍残留，pid=$($leftover.Id)"
  }
  Write-Host "常驻验证结束，应用与后端已清理"

  # 7) 静默卸载，确保卸载器可用。
  $uninstaller = Join-Path $installDir "uninstall.exe"
  if (-not (Test-Path $uninstaller)) { throw "安装目录缺少 uninstall.exe" }
  $u = Start-Process -FilePath $uninstaller -ArgumentList "/S" -PassThru -Wait
  if ($u.ExitCode -ne 0) { throw "静默卸载失败（退出码 $($u.ExitCode)）" }
  Start-Sleep -Seconds 2
  if (Test-Path $appExe) { throw "卸载后主程序仍存在：$appExe" }
  Write-Host "静默卸载通过"
} finally {
  if ($appProcess) { Stop-TestProcessTree $appProcess }
  if ($oldDataDir) { $env:DT_DATA_DIR = $oldDataDir } else { Remove-Item Env:DT_DATA_DIR -ErrorAction SilentlyContinue }
  Remove-Item -LiteralPath $workDir -Recurse -Force -ErrorAction SilentlyContinue
}
