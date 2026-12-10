# ZCODE_SIMPLIFIED_LLM_REPORT — 第五轮简化LLM整改报告

日期：2026-10-20
定位调整：**中国人工智能产业政策自动发现、相关性排序与推送候选生成系统**
（LLM为辅助筛选工具，非最终政策裁判；用户点击官方链接阅读原文并作最终判断）

---

## 一、修改了什么

| 模块 | 修改 |
|---|---|
| src/classifier.py | v4简化输出：三级relevance（high/medium/low，映射旧A/B/C兼容）；RESULT_KEYS_V4最小必填集（is_policy/relevance/reason/evidence/needs_review）；primary_domain/tags/summary降为非必填不阻塞；中文domains自动映射编码；**db_path依赖注入**（缓存禁止读全局库）；**真实调用计量**（tasks/http/retries/success/failed/cache_hits/tokens/unknown_token_events/费用） |
| config/policy_rules.yaml | 提示词v4：三级判定标准+边界约束（自然科学基金/高企用地/人才/节能/新闻/普通半导体默认low；正文不完整最高medium）+evidence连续原文硬约束 |
| src/pipeline.py | 6.1外壳检测（<600非空白字+通知特征+无附件→incomplete）；6.3失败清空当前分类字段（历史表保留）；review_pending同步needs_review=1；resume统计类型防御 |
| src/cli.py | **push命令**：`python -m src.cli push --days 1|7 [--level high|medium|all] [--format md|json] [--out FILE]` |
| src/database.py | incomplete/unknown纳入完整性CHECK；版本记录同步（字段补齐但版本落后的库自动对齐） |
| tests/ | 适配v4（primary非必填）、6.3新规（失败清空+历史保留+重试恢复）、缓存DI隔离断言、resume mock修复（吞掉的异常归零） |

## 二、已通过实际测试修复的问题

| 问题 | 修复证据 |
|---|---|
| 6.1 外壳误标complete | #7/8/15等4条回放改判incomplete+review_pending；新CHECK约束生效 |
| 6.2 边界政策高估 | 节能降碳#39/人才#38/用地#37/自科基金#72 全部excluded(low)；智能化改造#60判A转人工复核 |
| 6.3 失败残留旧结果 | 全库0条failed带relevance；测试覆盖"失败清空→历史保留→重试恢复" |
| 6.4 测试吞异常 | stderr Traceback从1→**0**；binding错误与MagicMock比较错误根治 |
| 6.5 缓存串库 | 隔离测试：临时库运行后正式库mtime/行数/缓存数全部不变✓ |
| 6.6 计量不准 | 见下方真实计量（区分任务/HTTP/重试/失败/未知token） |
| 6.7 schema不一致 | policies_v3.db版本记录2→3同步；两库声明=记录=实际字段一致 |

## 三、真实API调用与费用（本轮v4重验）

临时库：**data/policies_v5_eval.db**（全新schema v3建库+业务数据复制，未动任何历史库）

| 指标 | 第一批(40条) | 第二批(21条) | 合计 |
|---|---|---|---|
| 分类任务 | 40 | 21 | 61 |
| HTTP请求 | 42 | 21 | 63 |
| 重试 | 2 | 0 | 2 |
| 成功/失败 | 40/2 | 21/0 | 61/2 |
| 缓存命中 | 0 | 0 | 0（v4新提示词，全新键） |
| 输入token | 144,119 | 59,568 | 203,687 |
| 输出token | 74,990 | 30,882 | 105,872 |
| 未知token事件 | 2（失败请求token不可得，如实标记非0计） | 0 | 2 |
| 估算费用 | 0.2220 | 0.0915 | **0.3135 CNY** |

价格配置（.env可配，未硬编码）：输入0.5元/1M + 输出2.0元/1M。条数上限两批均触发生效（40/40、25上限内21完成）。

## 四、系统输出分布（不宣称准确率——待独立审核）

v5_eval全量87条（v4分类61条+待复核26条）：

| 相关性 | 数量 | 推送去向 |
|---|---|---|
| high(A) | 26 | 重点推送候选 |
| medium(B) | 19 | 建议查看候选 |
| low(C)/excluded | 16 | 不推送（保留筛选记录） |
| 待复核(review_pending) | 26 | 不自动推送，标注原因 |

**正文完整性**：complete 61 / attachment_failed 12 / summary_only 6 / incomplete 4 / needs_ocr 1 / unknown 3。
全部非complete记录 needs_review=1 且不进入自动推送。

**evidence逐字验证：61/61全部命中正文**（0编造）。

## 五、需要人工判断的样本

- data/eval/v5_review_for_audit.jsonl：87条全量（标题/URL/初筛状态/完整性/LLM相关性/理由/evidence逐字标记/推送去向），**auditor_verdict与auditor_notes全部空白**等待独立审核；
- 重点人工复核项：#60江苏智能化改造判high（正文含AI章节则合理）、#15能源双向赋能medium、12条attachment_failed、4条通知外壳incomplete。

## 六、当前真实来源覆盖（七态，不以登记冒充覆盖）

| 口径 | 地区数 |
|---|---|
| 1 地区已登记 | 45/45 |
| 2 来源已登记 | 45/45 |
| 3 来源已验证(verified) | 9/45（BJ/AH/GD/JS/LN/SX/SZ/XM/ZJ） |
| 4 来源已启用 | 11/45 |
| 5 能提取列表 | 18/45 |
| 6 能获取正文 | 15/45 |
| 7 最近真实采集成功 | 11/45 |
| 验证且启用 | 7/45 |

上海：经SH-ZCPT统一平台覆盖（列表/详情/区级过滤可用）；SH-JXW列表JS渲染保持disabled如实。
明细存data/source_coverage_stats.json。

## 七、测试命令与结果

```
python -m tests.test_remediation  → 56/56 OK，stderr零Traceback
python -m tests.test_screener     → 22/22 OK
隔离测试（6.5）                    → 正式库mtime/数据不变 ✓
schema一致性（6.7）                → 两库声明=记录=实际 ✓
push导出（四）                     → md/json输出验证 ✓
```

## 八、验收对照（任务九 12项）

1. AI专项判high ✓（#16/18/27/42/53等26条）
2. 宽泛标题不漏 ✓（天津场景创新/乌镇征集2/2进uncertain）
3. 普通金融/人才/土地/节能不进high ✓（4类边界全excluded）
4. 不完整→needs_review ✓（23/23，回放修复后0违规）
5. evidence逐字 ✓（61/61）
6. 失败不残留有效分类 ✓
7. 临时库不写正式库 ✓
8. 重复运行不重复分类/入库 ✓
9. 测试无吞掉的Traceback ✓（0条）
10. push导出最近一天/一周high/medium ✓
11. 来源覆盖区分七态 ✓
12. 无失控批量 ✓（两批条数上限均生效）

## 九、仍未完成的问题（如实）

1. GLM思考模型偶发finish=length（2/63次≈3%，预算耗尽重试后恢复）；
2. validation_failed不写缓存（失败重试会再调API——可考虑负面结果缓存）；
3. 21条classification_pending未分类（第二批上限25内完成21后达到票数——下一批继续）；
4. 独立审核未开始（v5_review_for_audit.jsonl空白待填），准确率不可宣称；
5. 来源验证且启用仅7/45地区；
6. issuer覆盖仍低；7-14天连续运行稳定性未观察。
