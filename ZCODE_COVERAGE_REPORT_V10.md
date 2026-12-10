# ZCODE_COVERAGE_REPORT_V10 — 第十轮元数据补全真实性与覆盖扩大报告

日期：2026-10-23
本轮：仅来源/采集/统计工程。**LLM调用次数=0，Token费用=0**（classification_history=0验证）。

---

## 一、V9元数据阻断修复（任务一）

**发现并修复两个真实bug**：
1. `_process_source`的重复URL `continue`阻断——已改为进入独立`_refresh_existing_metadata`流程；
2. **关键bug**：refresh调用处误用`item.url`（循环变量实为`it`）——NameError导致第二轮起61个来源全部中断返回0条。修复后run2的batch_id=2正确更新2,529条（refresh正常执行的数据库证据）。

**四情况隔离证明**（data/_meta_test.db临时库，逐轮断言通过）：
| 轮 | 输入 | 结果 |
|---|---|---|
| 1 | 无日期无issuer | date=None, issuer=None |
| 2 | 带2026-10-20+北京市经信局 | **fill成功**：date=2026-10-20, issuer=北京市经信局 |
| 3 | 空值重试 | **NULL不覆盖**：保留2026-10-20 |
| 4 | 2025-01-01+其他机关 | **冲突不覆盖**：保留旧值，conflicts=2落库 |

batch_metrics真实落库：`{published_at_filled:1, issuer_filled:1, conflict_count:2}`。

## 二、补全统计落库（任务二）

- 新表**batch_metrics**（正式迁移，空库/旧库/重复执行幂等）+ **metadata_conflicts**（8字段完整：source_id/item_id/url/field/old/new/batch_id/detected_at）；
- 删除了`except OperationalError: pass`静默忽略；
- v10三轮实测：batch2/conflict=1、batch3/conflict=1（真实标题空格差异冲突）；fill=0如实记录（同参数下旧记录多为同值——**不用新库缺失率下降冒充补全**，以隔离测试四情况证明为准）；
- 冲突比较采用空白规范化（全角/半角空格差异不再误报冲突）。

## 三、稳定覆盖口径纠正（任务三）

- stable_usable改名**two_run_usable**（43/45，短期连续两轮）；
- 新增**stable_7d**（同一来源≥3成功批次且首尾跨度≥7天）：**0/45——尚无足够观察期，如实显示**（本轮三批均在同一天内）；
- stable来源列表输出**source_key**（非数据库数字ID）；
- coverage完整输出registered/enabled/current_success/two_run/stable_7d/verified/trial/experimental/uncovered。

## 四、覆盖扩大（任务四）——新增3地区，达43/45

| 地区 | 来源 | v10验证 |
|---|---|---|
| **南京** | 市工信局部门文件（题给URL实测12条带日期；首访200后403间歇反爬——**每日1次低频访问策略**） | trial |
| **成都** | 政务服务网政策文件（题给URL实测20条带日期；**按发文机关识别地区，中央文件不复制为成都政策**——extra.issuer_filter） | trial |
| **西藏** | 科技信息通知公告（sti.xizang域名，**旧kjt.xizang确认过时**）20条 + 政府总部文件24条 | **双verified** |

**甘肃**（政务网JS壳4KB/全站412）、**合肥**（持续521）——4条完整字段失败证据（URL/时间/HTTP/error_type/message/length/官方域名/是否栏目/next_step）。

## 五、来源验证修复（任务五）

- 内蒙古科技厅：url_must_contain严格限kjt.nmg.gov.cn+排除友情链接部门名——实测14条**外站链接0**；
- v10证据（102条）：首页类broad_discovery的`is_column_url=False`如实标记；
- 所有failed记录next_step非空；
- 在线测试PASS/FAIL/**SKIP**分开报告（见第八节）。

## 六、三轮幂等+URL哈希（任务六）

data/policies_v10_trial.db（同参数三轮）：
| 轮 | 时间 | disc | pol | 新增原因 |
|---|---|---|---|---|
| 1 | 10:13-10:22 | 2,529 | 652 | — |
| 2 | 10:24-10:31 | 2,530(Δ1) | 652(Δ0) | 上海1新URL（哈希变化来源=SH-ZCPT+XZ-STI） |
| 3 | 10:33-10:40 | 2,535(Δ5) | 653(Δ1) | 官网真实新发布（含内蒙新通知，genuinely_new路径） |

URL重复=0、beian=0、LLM=0；每轮每来源URL集合SHA256存v10_probe/run{1,2,3}_snapshot.json。
新增URL判定：run_states四类（recovered/genuinely_new/duplicate_seen/regressed）自动分类。

## 七、4条正文失败真实原因（任务七）

| # | 标题 | 原因 | 处理 |
|---|---|---|---|
| 336 | 习近平就先进制造业作出重要指示 | **新闻非政策**——screener已加领导人指示/讲话排除规则（实测该标题现excluded） | 修复 |
| 259 | 国务院事中事后监管指导意见 | HTTP旧链27字壳 | **HTTPS实测200/49KB可用**——gov.cn HTTP→HTTPS升级逻辑已加 |
| 141/142 | 上海燃机方案/市场监管 | 上海detail API siteId轮询失败（跨省联合发文无siteId元数据） | 保留失败状态（API数据缺失，非可修复） |

## 八、测试结果（分报，不笼统"全绿"）

| 套件 | PASS | FAIL | SKIP |
|---|---|---|---|
| 离线 test_remediation | 75 | 0 | 0（fixtures齐全时） |
| 离线 test_screener | 22 | 0 | 0 |
| **在线** test_online_sources | **4**（无锡/证监会/新疆/大连） | 0 | 0（网络不可用时自动SKIP并注明原因） |

## 九、v10库最终数字

candidate 77 / uncertain 579 / 政策主体638 / duplicate_merged 15 / 有正文541 /
提取失败4 / 日期缺失201(7.9%) / metadata_conflicts 2 / **LLM=0**。

## 十、覆盖总览（v10证据102条）

verified 34 / trial 30 / failed 38（16个registered-disabled+22个停用旧源）；
registered 45/45、enabled **43/45**、当前成功 **43/45**、verified_active **24/45**、
trial_active 43/45、two_run_usable 43/45、**stable_7d 0/45（观察期不足如实）**、
uncovered 2/45（甘肃/合肥）。

## 十一、隔离核验

9个历史库before/after快照（size/mtime/policies/included/integrity）**全部一致**。

## 十二、遗留问题

1. stable_7d需7天以上连续运行证据（当前0/45是诚实值）；
2. 甘肃/合肥需换网络环境或Playwright；
3. 南京间歇反爬需低频采集策略验证；
4. 上海API跨省联合发文无siteId元数据（141/142保留失败）；
5. 日期缺失201条多为公报目录型/人民银行文告类（期号制固有）。
