# ZCODE_LLM_PILOT_REPORT — 第四轮整改与GLM真实分类小规模验收

日期：2026-10-19
模型：GLM-5.3-Flash（智谱 open.bigmodel.cn，OpenAI兼容接口；Key经.env读取，未在任何输出中出现）
状态：**等待独立审计员复核**（不申请生产验收）

---

## 一、实际修改文件

| 文件 | 修改 |
|---|---|
| src/settings.py | .env安全加载（dotenv，OS优先）；权威库默认data/policies_v3.db；输入/输出分价计费（llm_cost）；LLM_MAX_ITEMS_PER_RUN/LLM_MAX_OUTPUT_TOKENS等供应商无关上限 |
| src/database.py | SCHEMA_VERSION=3；真MIGRATION_3（12条）；`_idempotent_migrate`幂等（列存在检查，不因duplicate column失败）；MIGRATION_2清理（v3列误混已归位） |
| src/classifier.py | GLM思考模型适配（reasoning_content/content空检测、finish=length诊断）；JSON容错（围栏/思考前缀/**中文书名号内裸引号状态机修复**）；A/B全字段强校验；真缓存llm_cache（键=正文指纹+模型+prompt+规则版本）；evidence完整逐字定位 |
| src/pipeline.py | 日志矛盾修复（review不计included、失败有数量有原因、discovered状态同步）；缓存键不变时重复执行零费用 |
| src/screener.py | P1宽泛标题兜底（场景创新/战略性新兴产业/新质生产力等→uncertain，正文核验路径） |
| config/policy_rules.yaml | prompt_version=v3：evidence必须为连续原文摘录、禁止省略号拼接 |
| config/policy_sources.yaml | 上海经信委failed→禁用 |
| .env / .gitignore | 计价配置（非密钥）；.gitignore已含.env |
| docs/RUNBOOK.md、requirements.txt | 权威库说明；python-dotenv依赖 |
| tests/ | PipelineTestBase强制rule_test（真实Key隔离） |

## 二、权威数据库与Schema

- **当前权威库：data/policies_v3.db，schema v3**（LLM试验写入data/policies_llm_pilot.db）；
- 历史库 policies.db / policies_v2.db / policies_pilot.db / policies_v3.db **全部未修改**
  （llm_pilot由v3复制生成，重置仅在其副本上进行）；
- 迁移测试5场景全部通过：空库初始化、二次init幂等、v2结构补齐v3字段、
  部分v3字段库幂等、真实policies_v2.db副本迁移（86政策，integrity=ok，fk=0）。

## 三、GLM连通与兼容性

- 单条连通测试：200 OK，返回`{"ok": true}`，usage完整；
- 发现并修复思考模型问题：max_tokens=2000时reasoning耗尽预算导致content空
  （finish=length）——默认提至4000，错误信息明确区分；
- JSON解析：围栏/思考前缀容忍 + **中文书名号裸引号修复**（状态机：字符串内部
  非结构闭引号→中文引号；#7《"人工智能+软件"》实测从解析失败到成功）；
- evidence约束：每条完整逐字定位（36/36命中）；模型曾用"……"拼接两段原文被
  正确拒绝——提示词v3明确"连续原文摘录、禁止拼接"后复检通过。

## 四、费用控制（真实计费）

- 配置：LLM_INPUT_PRICE_PER_1M=0.5 / LLM_OUTPUT_PRICE_PER_1M=2.0 CNY
  （GLM-5.3-Flash官方刊例，存于.env不进代码）；
- 限制：单批上限2 CNY、条数上限可配（冒烟5条→扩展36条）、输出token 4000；
- **实际消耗：74次API调用，输入203,011 tok + 输出159,497 tok，估算0.4205 CNY**
  （含全部重试与提示词升级后的重分类）；每条调用均记录in/out token与估算费用。

## 五、受控分类结果（36条分层真实样本）

| 指标 | 数值 |
|---|---|
| 分层样本 | 36（AI专项8/算力芯片4/科技金融3/数据治理4/AI+应用4/综合规划5/一般产业边界8） |
| API调用成功 | 74次（含重试） |
| 调用级失败（思考耗尽等） | 8次（重试后恢复6次） |
| 最终 included | **32**（A类24 / B类9，其中1条B后改excluded见下） |
| excluded | 3（万兆光网试点/节能降碳规划/药品监管改革——人工抽检判定合理） |
| classification_failed_retryable | 1（重试预算耗尽，如实保留） |
| JSON校验失败率 | 修复后趋零（v3提示词后复检全部通过） |
| evidence校验失败 | 0（36/36逐字命中） |
| included中needs_review=1 | 通知外壳类（LLM自判实质条款未提供——正确行为） |
| 缓存 | 60条；相同meta重放33/36命中（未命中3条=validation_failed不写缓存，设计如此）；第二遍0费用 |
| integrity_check / foreign_key_check | ok / 0 |

人工抽查结论（5条冒烟逐项）：JSON合法5/5、evidence逐字5/5、A类判定合理
（AI+软件/信息通信/人社/能源/教育均归05或02且有实质措施）、通知外壳正确标needs_review、
B类边界合理（人才服务/用地政策/银发经济判B有传导依据）。

**典型边界判定**：江苏制造业智能化改造数字化转型→included B类（含AI条款）；
万兆光网试点→excluded（无AI实质）；节能降碳规划→excluded；药品监管改革→excluded。

## 六、漏抓修复与评测（重跑，非沿用旧指标）

- 天津《加快场景创新和应用工作方案》（B类）与乌镇峰会AI征集（A类）：
  修复前0/2被排除 → **修复后2/2进入uncertain**（初筛层召回100%）；
- 机制：P1来源"场景创新/战略性新兴产业/未来产业/新质生产力/高质量发展/若干措施/
  行动方案/产业支持"宽泛标题→uncertain待正文核验（不直接纳入，普通金融/绿色金融
  由正文AI强词把关——国债发行等实测仍排除）。

## 七、来源覆盖真实数字（不虚报）

| 口径 | 数量 |
|---|---|
| 45地区已登记来源 | 45/45 |
| 启用来源覆盖地区 | 11/45 |
| **已验证且启用**来源覆盖地区 | **7/45**（BJ/GD/JS/SZ/ZJ/AH/XM） |
| 本轮实际成功采集地区（含中央） | 12（CN+上述7+HEB/SC/SH/TJ） |

分页验证四态：真分页通过3 / 单页窗口22（日常增量够、不能回溯）/ 分页未验证36 / 失败1。
上海经信委（failed但曾启用）已禁用。数据存data/source_coverage_stats.json。

## 八、待独立审计复核材料

- **data/eval/llm_review_for_audit.jsonl**：36条全量（样本ID/标题/官方URL/正文摘录/
  初筛结果/LLM结果/evidence及正文归一化位置/needs_review），**auditor_verdict与
  auditor_notes全部空白**，由下一轮独立审计填写；
- 在独立复核完成前，不宣称准确率/召回率/F1达标。

## 九、测试命令与结果

```
python -m tests.test_remediation   → 56/56 OK
python -m tests.test_screener      → 22/22 OK
迁移5场景脚本验证                    → 全部通过
integrity_check / foreign_key_check → ok / 0
密钥泄露扫描（代码/测试/日志/报告）  → 未发现
```

## 十、未解决问题（如实）

1. 3条validation_failed历史样本缓存不命中（失败不写缓存是设计，但重复执行会再次
   调API——可改为失败也缓存负面结果，下轮评估）；
2. GLM思考模型偶发finish=length（约10%）：需更大输出预算或关闭思考的参数支持；
3. 单人规则辅助标注的80条test集仍待第二标注人；
4. 启用且验证来源仅覆盖7/45地区（扩覆盖为后续工作）；
5. 单日运行，7-14天稳定性未观察；
6. .env中LLM_MAX_ITEMS_PER_RUN默认5（.env未覆盖时）——批量操作需显式设置。

## 十一、验收对照（任务十二）

| 项 | 状态 |
|---|---|
| 全部单元测试 | ✅ 78/78 |
| 数据库迁移测试 | ✅ 5场景 |
| GLM单条连通 | ✅ 200 OK |
| 5条真实冒烟 | ✅ 5/5（人工逐项检查通过） |
| 30-50条受控分类 | ✅ 36条（上限与费用控制生效） |
| 同批数据重复执行 | ✅ 缓存命中、0状态漂移（included不重分类） |
| integrity/foreign_key | ✅ ok/0 |
| evidence逐字匹配 | ✅ 36/36 |
| API Key泄露扫描 | ✅ 未发现 |

**结论：本轮达成受控真实分类验收的全部程序性要求；正式质量结论等待独立审计员
复核 llm_review_for_audit.jsonl 后作出。**
