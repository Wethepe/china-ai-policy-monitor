# 卸载每日自动运行任务（仅删除任务计划，不动数据库/日志/项目文件）
$TaskName = "ChinaAIPolicyMonitor-Daily"
$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "[OK] 已删除任务计划: $TaskName"
} else {
    Write-Host "任务不存在: $TaskName"
}
