# ZCODE_COVERAGE_REPORT_V8 — 第八轮覆盖统计修复与真实采集证据报告

日期：2026-10-21
本轮范围：仅来源/采集/统计工程，**LLM调用次数=0，Token费用=0**（classification_history=0验证）。

---

## 一、第七轮事实数字纠正（任务三）

| 项 | 第七轮报告 | 实际（v7库） | 本轮口径 |
|---|---|---|---|
| 江西 | "98条" | 验证单页20条 / v7库60条 | **不再声称98**（API的total=98未存证，本轮验证证据按单页20条+库60条如实记录） |
| 宁波 | "23条" | v7库6条 | 按库实际记录 |
| 无锡 | "已攻克7条" | v7库0条（旧首页源失效） | 本轮用真实栏目**重新攻克**（见下） |
| 中央来源 | "11/11启用（trial恢复证监会）" | enabled 11/11属实；v7证据中证监会为**failed**（日期2/20） | 本轮修复日期后证监会**verified**（20/20带日期） |

## 二、本轮真实新增覆盖（全部实测）

| 地区 | 来源 | 实测 |
|---|---|---|
| **无锡** | 工信局公告公示 + 法规文件及解读（2栏目，替代失效首页源） | 15条+23条，日期15/15与21/23；首条即**《无锡市人工智能+标杆城市建设若干政策措施》征求意见**；正文抽查2/2成功 |
| **新疆** | 工信厅通知公告（旧科技厅路径404后替代） | 20条全带日期（先进装备制造实施意见征集等）；9渠道检查证据存v8_probe/xinjiang_attempts.json |

## 三、覆盖八层统计（data/source_coverage_v8.json，--verification指定v8证据）

| 层 | 数量 | 说明 |
|---|---|---|
| 1 registered | 45/45 | 登记齐全 |
| 2 enabled | 40/45 | 配置启用 |
| **3 current_scan_success** | **40/45** | 最近批次实际返回列表（含无锡/新疆） |
| 3b zero / 3d error | 0 / 0 | 无零条无异常地区 |
| 4 verified_active | **20/45** | 验证verified且启用（较上轮19+1） |
| 5 trial_active | 36/45 | verified+trial且启用 |
| 5b enabled_experimental | 4/45（大连/杭州/内蒙古/河北） | enabled但验证failed——**不计入可用覆盖** |
| 6 stable | 39/45 | 连续两批成功 |
| 8 uncovered | 5/45 | 成都/甘肃/合肥/南京/西藏 |

来源：总数98、verified 29 / trial 26 / failed 43（43=13个registered-disabled+30个已停用旧门户，均不计入覆盖）。
角色：policy_list 40 / notice_list 12 / broad_discovery 4 / news_only 29（未启用）/ registered_only 13。

## 四、coverage命令修复（任务2.1-2.4）

- `--verification` 真实决定输入（测试验证指定文件路径出现在输出）；
- 验证文件**不存在时报错退出**（不再静默回退旧62条文件）——测试覆盖；
- 与配置数量不一致输出警告（98 vs 62在测试中可见）；
- `--batch-id` 支持：最近批次口径与历史发现彻底分开（第3层用最近批次、第7层用历史）；
- 输出显示三个绝对路径+验证时间+记录数；
- enabled但failed→experimental层（4地区），不入verified/trial/stable——测试断言互斥。

## 五、采集质量修复

- **证监会日期**：列表"MM-DD"短日期补当年 + 全局beian/公安备案/微信链接排除——证监会 2/20→**20/20带日期**，状态failed→verified；
- **日期缺失**：14.9%（325/2177）；修复t20261020_ URL格式（贵州公报+9、黑龙江35/73）、湖北经信兄弟span容器（78%缺→**20/20**）、贵州公报标注目录型（期号制无独立日期，如实保持NULL+排除外省导航）；按源缺失清单存v8_probe/date_missing_by_source.json；
- **新闻/导航**：item_kind优先级policy>news>nav；NEWS词补齐（领导出席/讲话/召开）。

## 六、幂等性（任务十，v8全新库相同参数双跑）

- 第1轮（max-pages=1, --no-classify）：发现2,162 / 候选522；
- 第2轮（完全相同）：发现+15（**全部为吉林科技厅新页URL，附URL+日期清单于run2对比**，属官网分页内容更新非重复污染）；**同来源同URL重复=0**、raw_files(policy,url)重复=0、正文无空覆盖（complete但<50字=0）、日期未被NULL覆盖、beian链接=0；
- 97项测试全绿（新增8个第八轮用例：--verification选择/缺失报错/experimental互斥/双跑复算/无锡真实栏目/证监会日期/南京证据/批次状态）。

## 七、5个未覆盖地区（每地≥3渠道真实证据）

data/v8_failed_attempts.json（合并第七轮+第八轮记录，含URL/时间/HTTP状态/异常类型）：
- **成都**：门户/科技局/经信局/新经济委/发改委/大数据局=412/502/代理拒连；
- **甘肃**：全站412（公报/科技/工信/发改/兰州）；
- **合肥**：科技局521、发改/经信代理拒连；
- **南京**（本轮补齐4渠道）：市政府两栏目404、科技局移动版代理拒连、数据局200但JS渲染；
- **西藏**：科技厅502、门户栏目JS渲染、拉萨市政府（channelId=32hex非数字式CMS、listcont.js无公开接口）。
下一轮需Playwright级渲染或换网络环境。

## 八、v8库最终数字（data/policies_v8_trial.db）

发现2,177 / 候选526 / 有正文381 / 提取失败4 / 日期缺失325(14.9%) /
**LLM调用0** / 两批次均partial_failed（4条提取失败如实保留，含上海2条）。

## 九、中央10类对象实际状态

国务院库trial（详情JS，摘要兜底）/ 发改委verified / 工信部verified / 科技部trial /
财政部trial / 数据局trial / 网信办双栏trial / 人行verified / 金监总局verified /
**证监会verified（本轮日期修复后恢复）**——10/10启用，verified 6 + trial 5（网信办2源）。

## 十、历史库隔离核验

7个历史库（policies/v2/pilot/llm_pilot/v5_eval/v6_trial/v7_trial）included数与mtime
**运行前后全部一致**（快照文件v8_probe/historical_db_snapshot_before.json比对）。

## 十一、遗留问题（下一轮）

1. 5地区需浏览器渲染方案（建议单一通用Playwright适配器+限频）；
2. 大连/杭州/内蒙古/河北为experimental（验证failed但启用）——修复验证或停用待定；
3. 贵州公报目录型日期缺失是期号制固有——可从详情页回填；
4. 江苏jpage接口本轮验证超时一次（站点波动）——stable统计已按两批成功判定；
5. 证监会恢复verified后需连续两批观察其stable。

## 交付物

data/policies_v8_trial.db / source_verification_v8.json（98条）/ source_coverage_v8.json（八层）/
v8_failed_attempts.json / v8_probe/（快照+探测+日期清单）/ src/cli.py / src/crawlers/html_list.py /
config/policy_sources.yaml / tests（75+22=97全绿）/ 本报告。
