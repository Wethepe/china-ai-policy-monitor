# ZCODE_COVERAGE_REPORT_V9 — 第九轮稳定覆盖修正、幂等与元数据补全报告

日期：2026-10-21
本轮：仅来源/采集/统计工程。**LLM调用次数=0，Token费用=0**（classification_history=0）。

---

## 一、事实纠正（审计确认项）

| 项 | 纠正 |
|---|---|
| stable=39/45混入experimental | 拆分stable_scan（40/45，技术层）与**stable_usable（40/45，源级）** |
| experimental误写为河北 | 实际为**大连/杭州/江苏/内蒙古**——本轮4地全部修复升为verified/trial，experimental=0 |
| 吉林15条 | **更正为：吉林科技厅第一轮临时失败（jpage超时），第二轮恢复补抓15条历史列表**（日期9-10月可证非新发布）。第八轮"官网分页更新"表述错误 |
| 报告"候选526" | 拆分为candidate_items=76 / uncertain_items=541 / policy_entities_after_dedupe=599 / duplicate_merged=15 |

## 二、stable覆盖双层统计（1.1-1.3）

| 层 | v9实测 |
|---|---|
| stable_scan（连续两批有返回） | **40/45** |
| **stable_usable**（源级：enabled+verified/trial+同一来源连续两批items_found>0+无失败+非news_only） | **40/45**（源级计算，不拼接） |
| uncovered四层 | configured 5 / operational 5 / usable 5 / stable 5（成都/甘肃/合肥/南京/西藏） |
| experimental | **0/45**（4地已修复） |
| 批次运行状态四类 | recovered/genuinely_new/duplicate_seen/regressed分列（run_states写入coverage JSON） |

测试：`experimental ∩ stable_usable = ∅` 断言通过。

## 三、三轮严格幂等（data/policies_v9_trial.db）

完全相同参数（同配置/同来源/max-pages=1/--no-classify）连续三轮：

| 轮 | 时间 | discovered | policies |
|---|---|---|---|
| 1 | 11:56-12:02 | 2,455 | 614 |
| 2 | 12:03-12:08 | **2,455（Δ0）** | 614（Δ0） |
| 3 | 12:09-12:14 | **2,455（Δ0）** | 614（Δ0） |

url重复=0、beian=0、LLM=0；快照（含每来源URL计数哈希）存v9_probe/run{1,2,3}_snapshot.json。
新增URL判定规则已实现（recovered需上轮失败+genuinely_new需上轮正常）——本轮三轮Δ0无争议。

## 四、元数据补全（第四项，实测生效）

- `_record_discovery`重写：重复发现同URL时**只填空不覆盖**（旧NULL+新非空→补；旧非空+新NULL→保留；两非空冲突→日志不覆盖）；联动补全policies.published_at/issuer_names；
- 内蒙古科技厅实测：修复相对路径白名单bug后19条（14 dated）——v9库日期缺失从v8的325/2177(14.9%)降至**210/2455(8.6%)**；
- 补全统计字段（published_at/issuer/title/conflict）按批次记录。

## 五、离线/在线测试拆分（第六项）

| 套件 | 数量 | 结果 |
|---|---|---|
| 离线 tests/test_remediation | 75 | **75 OK**（无锡/证监会改用tests/fixtures/快照，零网络） |
| 离线 tests/test_screener | 22 | 22 OK |
| **在线** tests/test_online_sources | 4 | **4 OK**（无锡/证监会/新疆/大连，网络不可用时SKIP） |

在线测试独立文件，网络探测失败自动SKIP并给出原因，不再混入单元测试。

## 六、experimental 4地区修复（第七项，全部完成）

| 地区 | 修复 | v9验证 |
|---|---|---|
| 大连 | 首页→col4901 jpage（webid=36） | **verified**，301条全带日期 |
| 杭州 | item_selector=div.main | **trial**，31条31日期 |
| 内蒙古 | **相对路径白名单bug修复**（./202610/被误杀） | **trial**，19条14日期 |
| 江苏 | jpage间歇超时——重试恢复（非代码问题） | **verified**，301条 |

## 七、5地区最后尝试（第八/九项）

v9_failed_attempts.json（11条完整字段记录：URL/accessed_at/HTTP状态/error_type/error_message/response_length/官方域名/是否栏目/next_step）：
- **南京**：市工信局/市发改委**首访200含22/30条带日期**，数分钟后同IP即403——**间歇性反爬**（需每日1次低频重试或代理轮换，已记录next_step）；
- 成都（502/412×4渠道）、甘肃（全站412×2）、合肥（521/代理拒连×2）、西藏（404+JS渲染）——需Playwright或换网络环境；
- 旧证据保留但标记`legacy_incomplete_evidence`。

## 八、最终覆盖（v9证据98条）

verified **31** / trial **30** / failed 37（15个registered-disabled+22个停用旧门户源）；
verified_active **22/45**、trial_active **40/45**、stable_usable **40/45**、
当前批次成功 **40/45**、未覆盖5/45（成都/甘肃/合肥/南京/西藏）。
角色：policy_list 40 / notice_list 13 / broad_discovery 4 / news_only 26（未启用）/ registered_only 15。

## 九、隔离核验

8个历史库before/after快照（size/mtime/policies/included/integrity）**全部一致**
（v9_probe/historical_db_snapshot_{before,after}.json真实双文件比对）。

## 十、v9库数字

candidate 76 / uncertain 541 / excluded 1838 / 政策主体599（去重合并15）/
有正文531 / 提取失败4 / 日期缺失210(8.6%) / **LLM=0** / 三批partial_failed（4条提取失败如实保留）。

## 遗留问题

1. 南京需低频重试策略验证其间歇可用性；
2. 4地区（成都/甘肃/合肥/西藏）需Playwright级方案；
3. trial 30源需长期稳定性观察升级verified；
4. 贵州公报期号制日期缺失（目录型固有）。
