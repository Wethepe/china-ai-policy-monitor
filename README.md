# 中国 AI 政策每日监控

自动抓取中央与地方政府 AI 政策文件，经 LLM 富化（摘要/标签/相关性分级）后生成静态检索站点，并导出飞书推送候选。**全程运行在 GitHub Actions 上，无需本地服务器。**

## 每日流水线

每日 **北京时间 12:00**（UTC 04:00）由 [GitHub Actions](.github/workflows/daily.yml) 自动执行：

```
恢复数据库(data分支) → python -m src.cli daily
  ├─ 扫描 ~10 个政策来源（工信部/上海/江西/NFRA/ gov.cn 等）
  ├─ 正文提取 + 失败重试
  ├─ LLM 富化（智谱 GLM，新增优先 + 积压断点续跑）
  ├─ 重建静态站点 → 发布到 GitHub Pages
  └─ 导出当日推送候选（data/daily_reports/）
→ 飞书推送（run_notify --send，卡片含 A/B 类合并简报 + 站点按钮）
最后：数据库 WAL 合并后强推回 data 分支（持久层，无历史膨胀）
```

- **在线站点**：GitHub Pages（仓库 Settings → Pages，部署源为 Actions）
- **数据持久化**：`data` 分支仅含 `data/policies_live.db` + `notification_state.db`（快照式强推，不滚历史）；`data/raw/` 原始附件不持久化
- **密钥**：全部经仓库 Secrets 注入（LLM 6 项 + 飞书 3 项：`FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FEISHU_TARGETS_YAML`），`.env` 与目标配置不落仓库

## 本地开发 / 双轨运行

```powershell
# 手动跑一次（等价于 CI）
python -m src.cli daily

# 本地 Windows 计划任务（可选保留；与 CI 同时跑也无冲突，靠 runlock + 来源侧去重幂等）
# 安装/卸载：scripts/install_windows_task.ps1、scripts/uninstall_windows_task.ps1
```

若不再需要本地双轨，运行 `scripts/uninstall_windows_task.ps1` 即可，之后电脑无需开机。

## 仓库结构

| 目录 | 说明 |
|------|------|
| `src/` | 采集/分类/富化/建站/推送全部代码 |
| `config/` | 来源清单、地区、标签、通知配置 |
| `data/`（不进 git） | 数据库、原始附件、生成的站点 |
| `.github/workflows/daily.yml` | CI 定义 |

## 运维备忘

- 改运行时间：编辑 `daily.yml` 的 `cron`（UTC 时区）
- 轮换 LLM Key：仓库 Settings → Secrets → `LLM_API_KEY`
- 换飞书接收群/凭据：更新 Secrets `FEISHU_TARGETS_YAML`（目标定义）与 `FEISHU_APP_ID`/`FEISHU_APP_SECRET`
- 手动触发：Actions → daily → Run workflow
- 数据库重置：删除 `data` 分支，下次运行从空库开始
