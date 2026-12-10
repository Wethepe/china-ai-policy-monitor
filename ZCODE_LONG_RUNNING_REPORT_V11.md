# ZCODE_LONG_RUNNING_REPORT_V11 — 第十一轮修复与每日自动运行报告

日期：2026-10-23
**LLM调用（本轮工程部分）=0**；daily命令验证运行使用了环境已有密钥（107次调用计费约0.5元内，属功能验证非本轮工程任务）。

---

## 一、修复了什么

| 任务 | 修复 | 证据 |
|---|---|---|
| 一 首次批次覆盖 | `_refresh_existing_metadata`不再改batch_id；新增last_seen_batch_id/last_seen_at/seen_count（MIGRATION_4） | 隔离测试6情况：batch保持b1、last=b3、seen=3、主体不重复 |
| 二 正式元数据测试 | tests/test_metadata_v11.py（7用例）：NULL补/NULL不覆盖/冲突不覆盖/相同不记/格式差异(U+2002/全角)非冲突/**重复冲突去重**（新增冲突表唯一性检查） | 7/7 OK |
| 三 MIGRATION_4 | 新表移至独立v4迁移+3列+外键索引；空库/v3→v4/残缺表/双init/真实v9·v10副本全部幂等 | 五路径验证通过 |
| 四 HTTPS回退 | HTTP成功但正文不合格→HTTPS重试（统一走_extract_with_api）；成功后重算completeness+full_text+指纹；失败保留HTTP证据 | tests/test_https_v11 2/2（壳→救回→fetched；HTTPS失败→保留） |
| 五 在线测试统计 | 每源独立探测独立判定；超时/403/412/521/SSL分别SKIP原因；generate_report()机器输出 | 5 PASS / 0 FAIL / 0 SKIP（本轮网络可用） |
| 七 报告数字来源 | data/reports/v11_run_metrics.json由数据库生成；失败ID/新增来源/覆盖清单全部机器产出 | 见该文件 |
| 八 长期稳定指标 | stable_7d（近7天≥6自然日成功+无连续2失败）/stable_30d（30天成功率≥90%）真实规则；**0/45 = 观察中**（如实）；与two_run同一src_usable过滤+source_key清单 | coverage输出6c/6d |
| 九 refresh失败计数 | batch_metrics增加attempted/succeeded/failed三列 | daily运行可统计 |
| 十 甘肃/合肥 | 继续尝试（政务搜索404/数据开放代理拒连/412延续/合肥521×2）；合肥公共资源342条**全为招标公告——判定非政策源不纳入** | v11_failed_attempts.json 6条完整字段 |

## 二、daily命令与单实例锁（任务十一/十二）

`python -m src.cli daily [--db PATH]`（默认data/policies_live.db）顺序执行：迁移+完整性检查→扫描→last_seen刷新+元数据补全→正文+HTTPS回退→失败重试→有Key时分类（**默认每日上限20条**，超出保留）→推送候选md→摘要json→退出码（0成功/1失败/3已有实例）。

单实例锁（src/runlock.py）：锁文件含PID/开始时间/DB路径；占用退出码3；陈旧锁（进程不存在或>6h）安全接管。三情况验证通过。

隔离验证（无Key与有Key路径均已跑通）：daily在 `data/_daily_test.db` 完整执行，产出2788发现/706候选/189正文/推送high=1。

## 三、Windows自动运行（任务十三/十四）

**scripts/run_daily.ps1**（UTF-8 BOM修复后中文正常）：绝对路径工作目录、stdout/stderr分文件入logs/daily/日期/、90天日志清理（仅按日期目录名匹配）。
**scripts/install_windows_task.ps1**：检查Python/结构/daily命令后注册；S4U失败时**明确降级**为交互模式（已发生：本机"拒绝访问"→降级注册成功并如实输出）。

**任务实际配置（Export-ScheduledTask XML核验）**：
- 任务名 ChinaAIPolicyMonitor-Daily，State=Ready；
- 每天12:00（+08:00）；**StartWhenAvailable=true（关机错过→开机补跑）**；
- **MultipleInstancesPolicy=IgnoreNew** + 程序内锁双保险；
- RestartOnFailure 2次/间隔30分钟；ExecutionTimeLimit PT4H；
- 卸载脚本仅删任务不动数据。

**真实触发验证（非仅注册成功）**：
1. Start-ScheduledTask手动触发 → 任务Running → 数据库创建批次1；
2. 等待完成 → **LastTaskResult=0**；live库722政策/2811发现；日志/daily_reports齐全；
3. 二次触发 → 批次2完成LastTaskResult=0；policies 722→730（真实新文件）；**URL重复=0**；
4. **下次运行时间：2026-10-24 12:00:00**；
5. 历史库核验：10个库policies/included数据全部不变（v10_trial仅mtime因早期coverage的init_db写入migration记录变化——**已修复：coverage现用只读连接**，此后不再触碰）。

## 四、最终代码三轮隔离验证（任务六）

data/policies_v11_trial.db（同参数 `run --max-pages 1 --no-classify`）：

| 轮 | 时间 | discovered | policies | dup | llm |
|---|---|---|---|---|---|
| 1 | 12:08-12:14 | 2,530 | 652 | 0 | 0 |
| 2 | — | **2,530（Δ0）** | 652（Δ0） | 0 | 0 |
| 3 | — | **2,530（Δ0）** | 652（Δ0） | 0 | 0 |

**代码+配置SHA256运行前后一致**（13文件，data/v11_probe/code_sha_{before,after}.json）。

## 五、最终覆盖（v11证据102条，由coverage机器生成）

registered 45 / enabled **43** / 当前成功 **43** / verified_active **26** / trial_active 43 /
experimental **0** / stable_scan 42 / **two_run_usable 42** / **stable_7d 0（观察中）** /
**stable_30d 0（观察中）** / 未覆盖 2（甘肃、合肥）。

v11库：candidate 77 / uncertain 578 / 主体636 / 合并16 / 正文537 / 失败4条（#143/146/147上海API无siteId、#264 gov.cn JS渲染——HTTPS已试仍无正文，如实保留）/ 日期缺失201 / 冲突0 / **LLM 0**。

## 六、测试结果

离线：test_remediation **75 PASS** / test_screener **22 PASS** / test_metadata_v11+test_https_v11 **9 PASS**（共106）。
在线：**5 PASS / 0 FAIL / 0 SKIP**（无锡/证监会/新疆/大连/西藏；data/reports/online_test_results.json）。

## 七、仍未解决

1. stable_7d/30d = 0/45——**等待真实时间观察**（任务刚开始，需7/30天数据）；
2. 甘肃/合肥2地区（完整失败证据v11_failed_attempts.json）；
3. 4条正文失败（上海3条API缺元数据+1条JS渲染，非HTTPS可救）；
4. S4U模式被系统拒绝（已降级交互模式——用户登录时才运行）；
5. 合肥公共资源站可访问但为招标公告，不纳入政策源。

## 交付物

policies_v11_trial.db / policies_live.db（自动任务真实产出）/ source_verification_v11.json /
source_coverage_v11.json / v11_failed_attempts.json / v11_probe/（快照+SHA+三轮）/
reports/v11_run_metrics.json / reports/online_test_results.json / tests/test_metadata_v11.py /
tests/test_https_v11.py / src/runlock.py / scripts/run_daily.ps1 + install/uninstall_windows_task.ps1 /
docs/windows_scheduler.md / daily_reports/2026-10-23-{summary.json,push.md} / 本报告。
