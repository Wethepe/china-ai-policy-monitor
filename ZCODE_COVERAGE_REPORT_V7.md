# ZCODE_COVERAGE_REPORT_V7 — 第七轮覆盖统计修复与来源扩大报告

日期：2026-10-20

---

## 〇、第六轮事实口径纠正（任务十二）

- 第六轮试运行**实际进行了正文抓取**（policies_v6_trial.db 有正文、raw_files与提取失败记录），
  未运行的只是 **LLM分类**，此前表述"没有正文抓取"不准确；
- 第六轮批次状态为 **partial_failed**（含2条上海正文提取失败）；
- 36地区是"**发现覆盖**"，不是全部"稳定政策列表覆盖"；严格verified且enabled的地方地区当时只有7个；
  新增地区主要属 **trial或broad_discovery**。

## 一、覆盖成果（第七轮末，全部经实测）

| 层级 | 口径 | 数量 |
|---|---|---|
| 稳定政策列表 | verified + enabled | **19/45** 地区（来源级verified 27个） |
| 试运行列表 | trial/verified/mixed + enabled | 34/45 |
| 发现覆盖（启用） | enabled来源 | **40/45** |
| **实际采集发现** | v7库两轮运行实测 | **38/45**（无锡/新疆本轮列表返回0条，来源保留待复查） |
| 登记未采集 | registered-disabled | 5/45（成都/甘肃/合肥/南京/西藏） |

中央10对象：**11/11来源全部启用**（verified 4 + trial 7）。
v7两轮实测：发现 **2,343条**（新增208条均为不同URL，跨批同URL=0，幂等✓）、
政策候选554、有正文379、提取失败4、待复核127。日期缺失 **15%**（2,262条时代466缺失→改善）。

## 二、本轮新攻克地区（4个，含2个技术突破）

| 地区 | 突破方式 | 实测 |
|---|---|---|
| **江西** | 逆向 `/searchManuscript` JSON API（channelId取自页面源码；返回文号/发文机构/成文日期元数据） | 98条省政府文件，全字段 |
| **山东** | jpage dataproxy逆向（支持webid/绝对path参数增强） | **109条全带日期**，含AI OPC创新行动方案 |
| **宁波** | 科技局静态首页 broad_discovery | 23条带日期（科技型中小企业名单公示等） |
| **无锡** | 工信局静态首页 broad_discovery | 7条带日期 |

**5个最终失败地区的真实尝试证据**（data/r7_failed_attempts.json，每地≥3渠道）：
成都（门户/科技局/经信局/新经济委=412/502反爬）、甘肃（全站412）、合肥（521/代理拒连）、
南京（全站403）、西藏（502+JS渲染非江西CMS）。下一步需Playwright级渲染或换网络环境。

## 三、修复清单（对应任务）

| 任务 | 修复 | 测试证据 |
|---|---|---|
| 3.1 coverage --db/--out | 参数真实生效、显示绝对路径、--out不覆盖默认文件 | test_coverage_db_and_out / test_coverage_out_no_clobber |
| 3.2 重复注册 | push/coverage各1份注册；push重复SQL删除 | grep计数=1 |
| 3.3 统计口径 | 七态基于"只统计enabled+当前证据"；内蒙古旧导航源已禁用不计入 | test_disabled_source_not_counted |
| 4 验证证据 | 95源全量重验 → source_verification_v7.json（source_role五类+items/nav/news/date计数+detail+pagination+problems） | test_v7_evidence_roles |
| 5 高噪声源 | 12个来源配置exclude_titles/url_must_contain/精确selector（广州/杭州/大连/新疆/苏州/湖北经信/湖南/青海/宁夏/内蒙古/湖北科技日期容器） | 湖北科技厅日期15/15 |
| 6 日期提取 | 四级回退（容器兄弟→URL路径→title/data属性→time标签）；缺失保持NULL | test_missing_date_stays_null；缺失率20%→15% |
| 7/8 剩余地区 | 4地攻克+5地证据留档；jx_api新适配器+jpage增强（不复制爬虫代码） | 江西API/山东jpage实测 |
| 10 新闻/导航 | item_kind三级优先（policy>news>nav）；NEWS词补齐（领导出席/讲话/召开） | test_nav_and_news_kind |
| 11 日志复算 | 续跑行excluded恒0（review不计入）；扫描行可从discovered复算 | test_resume_log_excluded_zero / test_scan_log_matches_discovered |
| 13 隔离试运行 | v7库两轮：跨批同URL=0、policies不重复、已有正文不被空覆盖 | 实测（见上） |
| 14 测试 | 67/67通过（新增11个第七轮用例）+screener 22/22 | 全绿 |

## 四、五态与角色分布（95源证据）

状态：**verified 27 / trial 24 / failed 44**（failed含13个registered-disabled旧源与29个已停用无效旧门户源——均不计入覆盖）。
角色：policy_list 39 / notice_list 10 / broad_discovery 4 / news_only 29（旧门户误判源，未启用）/ registered_only 13。

## 五、诚实声明

- 40/45为"启用发现覆盖"，**不是**45稳定列表覆盖：严格verified+enabled地方地区19/45；
- 无锡/新疆启用但本轮列表返回0（验证时曾通过）——待下轮复查是否站点变动；
- 5地区（成都/甘肃/合肥/南京/西藏）需浏览器渲染，未伪造完成；
- LLM未运行、零API费用；历史6个数据库included数与mtime核验**全部未变**。

## 六、交付物清单

src/cli.py（coverage修复）/ src/crawlers/jx_api.py（新）/ src/crawlers/jpage.py（增强）/
src/crawlers/html_list.py（日期四级）/ src/verify_sources.py（role+证据）/ src/pipeline.py（日志）/
config/policy_sources.yaml（95源）/ data/source_verification_v7.json / data/source_coverage_v7.json /
data/policies_v7_trial.db / data/r7_failed_attempts.json / tests（67用例）/ 本报告。
