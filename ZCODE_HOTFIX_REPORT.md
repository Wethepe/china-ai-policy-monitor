# 定向修改报告：计划任务Python路径固定

日期：2026-10-23

## 修改文件

| 文件 | 修改 |
|---|---|
| `scripts/run_daily.ps1` | 新增必填参数 `-PythonExe`（由任务传入）；删除运行时 `Get-Command python` 动态查找；解释器不存在/启动失败/无法 `import src` 时明确报错并 `exit 2`；路径全部用 `-LiteralPath` + 引号包裹（兼容空格与中文） |
| `scripts/install_windows_task.ps1` | 安装时 `Resolve-Path` 解析 Python 绝对路径并**双验证**（`-c "import src"` 与 `-m src.cli daily --help`）；路径作为 `-PythonExe "..."` 参数固定进任务 Action |
| `docs/windows_scheduler.md` | 写明固定路径机制、当前路径与更换环境后的重装方法 |

未改动：采集、分类、数据库、来源配置、LLM规则、任务计划设置（任务名/每天12:00/StartWhenAvailable/IgnoreNew/重试2次30分钟/4小时上限/Interactive模式全部保持）。

## 固定的Python绝对路径

```
D:\Anaconda3\python.exe
```
（Python 3.10.9；安装时双验证通过）

## 任务Action实际内容（Export-ScheduledTask核验）

```xml
<Command>powershell.exe</Command>
<Arguments>-NoProfile -ExecutionPolicy Bypass -File "D:\AI应用\Zcode\政策文件抓取\scripts\run_daily.ps1" -PythonExe "D:\Anaconda3\python.exe"</Arguments>
<WorkingDirectory>D:\AI应用\Zcode\政策文件抓取</WorkingDirectory>
```

项目路径与Python路径含中文/空格均正确引号包裹；`Get-ScheduledTask` 确认 `ContainsPythonAbsPath=True`。

## 验证结果

| 项 | 结果 |
|---|---|
| run_daily.ps1 代码行无 `Get-Command` 调用（仅注释提及） | PASS |
| `D:\Anaconda3\python.exe -c "import src"`（项目目录下） | exit 0 |
| `D:\Anaconda3\python.exe -m src.cli daily --help` | exit 0 |
| 任务 State | Ready |
| 下次运行时间 | 2026-10-24 12:00:00 |
| 每天12:00触发（DaysInterval=1） | 确认 |
| 历史数据库 | 未修改（policies.db 86/live 730/v11 652，mtime不变） |
| LLM调用 / 正式采集 | 本轮未执行（零调用） |

## 效果

Python环境变化（PATH改变、Anaconda迁移、版本切换）后，任务将**明确报错**（"Python解释器不存在: <路径>…请重新运行 install_windows_task.ps1"，退出码2并触发任务失败重试逻辑），而不会静默换用另一个解释器；重装一条命令即可修复。
