# Windows 每日自动运行配置说明

## 安装

以当前用户运行 PowerShell：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_windows_task.ps1
```

安装脚本会：
- 解析当前可用的 **Python 解释器绝对路径**，并双验证（`python -c "import src"` 与
  `python -m src.cli daily --help` 均须通过）；
- 将该绝对路径**固定写入计划任务参数**（`-PythonExe "D:\Anaconda3\python.exe"`），
  之后每日运行不再依赖 PATH——系统 PATH、Anaconda 环境或 Python 版本变化
  不会静默换用其他解释器；
- 检查项目结构和 daily 命令；
- 注册计划任务 `ChinaAIPolicyMonitor-Daily`；
- 默认每天 **12:00**（本地时间，Asia/Shanghai）运行；
- **到点未开机则下次开机补跑**（StartWhenAvailable）；
- 失败后 **30 分钟重试，最多 2 次**；
- 最长运行 **4 小时**；
- **MultipleInstancesPolicy=IgnoreNew**（防止重复实例；程序内另有单实例锁双保险）；
- 优先注册为"无论用户是否登录都运行"（S4U）；若系统要求凭据则明确降级为"仅登录时运行"；
- 输出任务实际 XML 配置供审计。

## 每日运行内容

任务执行 `python -m src.cli daily`（经 `scripts/run_daily.ps1` 包装）：

1. 数据库迁移与完整性检查（`data/policies_live.db`）；
2. 扫描全部启用来源；
3. 新发现写入 + 已有链接 last_seen/seen_count 刷新 + 元数据补空；
4. 新候选正文与附件提取（含 HTTPS 回退）；
5. 之前失败正文重试；
6. 有 LLM API Key 时分类新增候选（默认每日最多20条，超出保留到次日）；
   无 Key 时采集正常完成，分类保留 pending；
7. 生成推送候选 `data/daily_reports/YYYY-MM-DD-push.md`；
8. 生成运行摘要 `data/daily_reports/YYYY-MM-DD-summary.json`。

## 日志

- 位置：`logs/daily/日期/run-HHmmss.out.log` / `.err.log`（stdout与stderr分开）；
- 保留最近 **90 天**，到期自动清理（仅清理 `logs/daily/` 下按 `yyyy-MM-dd` 命名的目录）；
- 日志不打印 API Key（密钥仅通过 `.env` 或环境变量读取）。

## 手动运行与退出码

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run_daily.ps1
```

退出码：`0` 成功 / `1` 失败 / `3` 已有实例运行中。

## 真实验证（安装后执行一次）

```powershell
# 1 任务存在与下次运行时间
Get-ScheduledTask -TaskName ChinaAIPolicyMonitor-Daily
Get-ScheduledTaskInfo -TaskName ChinaAIPolicyMonitor-Daily

# 2 手动触发
Start-ScheduledTask -TaskName ChinaAIPolicyMonitor-Daily
# 3 等待完成后检查
Get-ScheduledTaskInfo -TaskName ChinaAIPolicyMonitor-Daily   # LastTaskResult=0
Get-Content "logs\daily\<日期>\run-*.out.log" -Tail 30
Get-Content "data\daily_reports\<日期>-summary.json"
```

## 更换Python环境后重新安装

当 Python 安装位置变化（如升级 Anaconda 或改用虚拟环境）导致每日任务报
"Python解释器不存在"时，重新运行安装脚本即可固定新路径：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_windows_task.ps1
```

当前固定路径：`D:\Anaconda3\python.exe`（Python 3.10.9，2026-10-23 安装时验证）。

## 卸载

```powershell
powershell -ExecutionPolicy Bypass -File scripts\uninstall_windows_task.ps1
```

仅删除任务计划；数据库、日志和项目文件不受影响。

## 可选：唤醒计算机运行

任务计划程序 GUI → ChinaAIPolicyMonitor-Daily → 条件 → 勾选"唤醒计算机运行此任务"（需管理员权限，脚本默认不设置）。
