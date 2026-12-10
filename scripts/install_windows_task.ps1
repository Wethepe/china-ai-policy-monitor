# 安装Windows计划任务 ChinaAIPolicyMonitor-Daily
# 用法: powershell -ExecutionPolicy Bypass -File scripts\install_windows_task.ps1
# 安装时解析当前Python解释器绝对路径，双验证后固定写入任务参数；
# 之后运行不再依赖PATH（环境变化不会静默换解释器）。
$ErrorActionPreference = "Stop"
$TaskName = "ChinaAIPolicyMonitor-Daily"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$RunScript = Join-Path $ProjectRoot "scripts\run_daily.ps1"

Write-Host "=== 安装每日自动运行任务 ==="
Write-Host "项目目录: $ProjectRoot"

# ---- 1 解析Python绝对路径 ----
$PythonCandidate = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $PythonCandidate) { Write-Error "未找到python，请先安装Python并加入PATH"; exit 1 }
$PythonExe = (Resolve-Path -LiteralPath $PythonCandidate).Path
Write-Host "解析到的Python绝对路径: $PythonExe ($(& $PythonExe --version 2>&1))"

# ---- 2 双验证：解释器存在 + import src + daily --help ----
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    Write-Error "Python解释器不存在: $PythonExe"; exit 1
}
Push-Location $ProjectRoot
try {
    & $PythonExe -c "import src" 2>$null
    if ($LASTEXITCODE -ne 0) { Write-Error "该解释器无法导入项目包src: $PythonExe"; exit 1 }
    Write-Host "验证通过: $PythonExe -c 'import src'"
    & $PythonExe -m src.cli daily --help 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { Write-Error "该解释器执行 'src.cli daily --help' 失败: $PythonExe"; exit 1 }
    Write-Host "验证通过: $PythonExe -m src.cli daily --help"
} finally {
    Pop-Location
}

# ---- 项目结构检查 ----
foreach ($d in @("src", "config", "data")) {
    if (-not (Test-Path (Join-Path $ProjectRoot $d))) {
        Write-Error "项目目录缺失: $d"; exit 1
    }
}
Write-Host "项目结构检查通过"

# 已存在则先删除
$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing) {
    Write-Host "任务已存在，先删除旧任务"
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}

# ---- 3 固定Python绝对路径进任务参数 ----
# 正确处理项目路径与Python路径中的空格与中文：整段引号包裹
$Argument = "-NoProfile -ExecutionPolicy Bypass -File `"$RunScript`" -PythonExe `"$PythonExe`""
$Action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument $Argument `
    -WorkingDirectory $ProjectRoot

$Trigger = New-ScheduledTaskTrigger -Daily -At "12:00"

# 设置：错过补跑 + 30分钟重试最多2次 + 最长4小时 + 单实例（保持不变）
$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 30) `
    -ExecutionTimeLimit (New-TimeSpan -Hours 4) `
    -MultipleInstances IgnoreNew

# 先尝试"无论是否登录都运行"，失败则明确降级
$RunLevel = "Limited"
try {
    $Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType S4U -RunLevel $RunLevel
    Register-ScheduledTask -TaskName $TaskName -Action $Action `
        -Trigger $Trigger -Settings $Settings -Principal $Principal -ErrorAction Stop | Out-Null
    Write-Host "[OK] 已注册为'无论用户是否登录都运行'(S4U)模式"
} catch {
    Write-Host "[降级] S4U模式失败: $($_.Exception.Message)"
    Write-Host "降级为'只有用户登录时运行'"
    $Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel $RunLevel
    Register-ScheduledTask -TaskName $TaskName -Action $Action `
        -Trigger $Trigger -Settings $Settings -Principal $Principal | Out-Null
    Write-Host "[OK] 已注册为交互模式（仅登录时运行）"
}

# 输出实际配置供审计
Write-Host "`n=== 任务实际配置 ==="
Get-ScheduledTask -TaskName $TaskName | Select-Object TaskName, State | Format-List
$info = Get-ScheduledTaskInfo -TaskName $TaskName
Write-Host "固定Python路径: $PythonExe"
Write-Host "下次运行时间: $($info.NextRunTime)"
Write-Host "上次运行时间: $($info.LastRunTime)"
Write-Host "上次运行结果: $($info.LastTaskResult)"
Write-Host "`n=== 任务XML ==="
Export-ScheduledTask -TaskName $TaskName
