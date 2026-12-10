# 每日运行包装脚本（PowerShell）
# 用法: powershell -ExecutionPolicy Bypass -File scripts\run_daily.ps1 -PythonExe "C:\path\to\python.exe"
# PythonExe 由计划任务传入（安装时固定），脚本不再通过Get-Command动态寻找解释器。
param(
    [Parameter(Mandatory = $true)]
    [string]$PythonExe
)

$ErrorActionPreference = "Continue"

# 项目根目录（脚本所在目录的上一级）
$ProjectRoot = Split-Path -Parent $PSScriptRoot

# ---- Python解释器校验：不存在或不可用 => 明确报错 + 非零退出码 ----
if ([string]::IsNullOrWhiteSpace($PythonExe)) {
    Write-Error "未提供 -PythonExe 参数。任务需由 install_windows_task.ps1 注册并传入固定的Python绝对路径。"
    exit 2
}
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    Write-Error "Python解释器不存在: $PythonExe （环境可能已变化，请重新运行 scripts\install_windows_task.ps1）"
    exit 2
}
$PythonExe = (Resolve-Path -LiteralPath $PythonExe).Path

# 启动自检：能执行且能import项目包
& $PythonExe -c "import sys; sys.exit(0)" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Error "Python解释器启动失败: $PythonExe"
    exit 2
}
Push-Location $ProjectRoot
try {
    & $PythonExe -c "import src" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Python无法导入项目包src（检查环境与项目依赖）: $PythonExe"
        exit 2
    }
} finally {
    Pop-Location
}

# ---- 日志目录 logs/daily/日期/，stdout与stderr分开 ----
$Date = Get-Date -Format "yyyy-MM-dd"
$LogDir = Join-Path $ProjectRoot "logs\daily\$Date"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Stamp = Get-Date -Format "HHmmss"
$Stdout = Join-Path $LogDir "run-$Stamp.out.log"
$Stderr = Join-Path $LogDir "run-$Stamp.err.log"

Write-Host "[$(Get-Date)] 启动每日运行: $PythonExe -m src.cli daily"
Write-Host "项目目录: $ProjectRoot"
Write-Host "日志: $Stdout / $Stderr"

$env:POLICY_DB_PATH = Join-Path $ProjectRoot "data\policies_live.db"

Set-Location $ProjectRoot
# 注意：日志由系统重定向；程序自身不打印API Key（密钥仅经环境变量/.env读取）
& $PythonExe -m src.cli daily 1> $Stdout 2> $Stderr
$ExitCode = $LASTEXITCODE
Write-Host "[$(Get-Date)] 完成，退出码: $ExitCode"

# 清理90天前日志（仅限logs/daily下按日期命名的目录）
$Cutoff = (Get-Date).AddDays(-90)
Get-ChildItem -Path (Join-Path $ProjectRoot "logs\daily") -Directory -ErrorAction SilentlyContinue |
    Where-Object {
        $name = $_.Name
        if ($name -match '^\d{4}-\d{2}-\d{2}$') {
            try { [datetime]::ParseExact($name, "yyyy-MM-dd", $null) -lt $Cutoff } catch { $false }
        } else { $false }
    } |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

exit $ExitCode
