# ZCODE LLM 政策信息富化报告（第十二轮）

日期：2026-10-23
分类版本：`glm_simplified_enrichment_v1`
隔离验收库：`data/enrich_trial/policies_enrich_trial.db`（生产库副本，730条）

---

## 一、现状核查结论（修改前实测，非照抄历史报告）

生产库 `data/policies_live.db`（schema v4，Windows每日12:00任务读取的正是该库）：

| 指标 | 实测值 |
|---|---|
| policies总数 | 730 |
| fetch_pending / classification_pending / review_pending | 294 / 195 / 153 |
| fetched / included / excluded / classification_failed | 71 / 6 / 3 / 1 |
| 完成LLM分类（mode=llm且classified） | 9 |
| relevance A/B | 4 / 2 |
| 有summary / 有primary_domain / 有tags关联 | **0 / 0 / 0** |
| 有发文单位文字 / policy_departments关联 | 77 / 26 |
| classification_history | 307条，其中297条是"已达单批LLM成本上限"垃圾记录 |

**发现的三个真实缺陷（均已修复）：**

1. **每日LLM条数上限bug**：`cmd_daily` 在 `from src import settings` 之后才设置
   `LLM_MAX_ITEMS_PER_RUN` 环境变量——settings模块级常量在import时已固化为默认值5，
   环境变量永不生效。实际每天最多5条富化，且超限后每条积压都写一条
   "已达上限"history（297条垃圾记录的来源）。
2. **旧v4提示词不产出富化字段**：summary/primary_domain/tags为可选，导致三字段
   覆盖率为0；daily也不重建网页。
3. **发文单位错误切割**：实测 `#56 "工业和信息化部等五部门办公厅（秘书局"`+
   `"综合局"` 被切成两个机关；`#12` 把标题句子切成机关。

Windows任务 `ChinaAIPolicyMonitor-Daily` 每天12:00调用
`python -m src.cli daily`（经 `scripts/run_daily.ps1`，固定Python路径
`D:\Anaconda3\python.exe`）。**本轮未改动任务注册与运行时间，调用命令不变，
无需重新注册。**

---

## 二、交付内容

### 2.1 代码与配置

| 文件 | 内容 |
|---|---|
| `src/enrich.py`（新增） | 受控标签词表加载/别名归一化/正文支持校验；富化输出结构校验器（11个字段+evidence逐字定位+省略号拼接拒绝+思考前缀/围栏/裸引号JSON修复）；`Enricher` LLM调用器（退避/限速/费用计量/未知token事件/缓存键含DB路径盐防跨库污染） |
| `src/enrich_pipeline.py`（新增） | 两级优先级选片（当天新增→历史积压）；结果落库（幂等：领域/标签/部门关联INSERT OR IGNORE）；断点续跑（同版本+正文未变跳过）；确定性发文单位回填（不调用LLM） |
| `src/metadata.py`（重写） | 发文单位确定性优先级链：official_api → 正文头 → 落款 → 标题（转发区分转发单位与原机关）；联合发文拆分（顿号/空格/会同/联合/与）；"等N部门"缩略提取+joint_abbrev标记；括注剥离；白名单（中共中央/国务院等）；每个结果带normalized/source/confidence/supporting_text |
| `src/database.py` | 幂等迁移v5（见2.2） |
| `src/cli.py` | 新增 `enrich` 子命令；重写 `cmd_daily`（新增优先富化+确定性回填+重建网页+推送md/json双导出） |
| `src/build_policy_site.py` | low桶（included+C保留审计）；等待自动分析文案；统计新增 wait_llm/llm_retry/included_low；详情页新增 classified_at/classification_model/enrichment_version |
| `src/site_assets/app.js` | 列表页新增"low·低相关"标签页；首页四卡改为 high/medium/low+等待自动分析+LLM失败待重试；详情侧栏新增分类模型/分类时间/富化版本 |
| `src/feishu/cards.py` | 卡片优先显示一句话摘要；摘要/发文单位缺失显示"暂未识别"（不丢弃高相关） |
| `config/policy_tags.yaml`（新增） | 60个受控标签（技术10/基础设施8/政策工具13/数据治理10/应用行业12）+别名表；改标签不需要改Python代码 |
| `config/policy_rules.yaml` | 新增 `enrichment_version` 与 `llm_enrichment_prompt`（完整版式要求写入提示词；正文不完整封顶medium+needs_review） |

### 2.2 数据库迁移 v5（幂等，已在空库/生产副本/重复初始化上测试）

- `policies`：`issuer_extraction`（JSON：每机关name/normalized/source/confidence/supporting_text+flags）、`enrichment_version`
- `classification_history`：`cost_estimated`、`call_status`、`finish_reason`
- `policy_departments`：`extraction_source`（CHECK五值）、`extraction_confidence`、`supporting_text`
- 新表 `enrich_runs`：每次运行的条数/缓存/调用/token/费用/未知token事件/上限原因

生产库尚未应用v5（下次daily自动迁移，幂等安全）。

### 2.3 enrich CLI

```
python -m src.cli enrich --db data/policies_live.db --limit 20
  --dry-run           只列选片不调用LLM
  --no-new-first      纯FIFO处理积压
  --retry-failed      包含classification_failed_retryable（默认已含）
  --max-cost N        本批费用上限（CNY）
  --model NAME        覆盖模型
  --rebuild-site      完成后重建静态网页
  --export-push FILE  完成后导出推送候选JSON
  --backfill-issuers  只做发文单位确定性回填（不调用LLM）
```

一次性积压处理命令（限量限费用断点续跑）：

```
python -m src.cli enrich --db data/policies_live.db --limit 100 --max-cost 5
```

无Key时：`run()` 返回 `llm_used=False`，不写任何history记录，状态保持
classification_pending，绝不负向判为失败政策。

### 2.4 daily流水线（新顺序）

来源扫描 → 新链接入库 → 正文/附件提取 → 确定性元数据 → **当天新增LLM富化
（上限20条/日）** → 剩余预算处理积压 → 发文单位确定性回填（免费）→
重建静态网页 → 推送候选（md+json）→ 摘要JSON。
单实例锁、12:00任务、来源覆盖（43/45）全部不变。

---

## 三、真实小样本验收（隔离副本，GLM glm-5.3-flash 真实调用）

**过程发现并修复的模型问题**：glm-5.3-flash为"始终思考"模型——
`thinking.type=disabled/low` 均被400拒绝（code 1210），必须 `enabled`；
且reasoning与content共享max_tokens预算，4000不够（content空finish=length），
已改为 max(配置, 16000)。

| 指标 | 结果 |
|---|---|
| 成功富化 | **39条**（超出任务要求的20条样本） |
| 相关性分布 | high 6 / medium 17 / low 14（+2条后续批次） |
| **evidence逐字命中正文** | **39/39 全部命中**（复核脚本 `scripts/verify_enrich_trial.py`） |
| 受控标签 | 39/39 全部来自词表（含别名归一化+正文证据过滤） |
| high/medium主领域缺失 | 0（comprehensive存'99'） |
| 结构合法（枚举/布尔/必填） | 39/39 |
| 有摘要/有理由 | 39/39 |
| 真实调用 | 39次成功 + 19次http_failed（思考token问题修复前，已进重试队列） |
| token | in=166,214 / out=135,374 |
| **费用** | **0.3539 CNY**（约0.0096元/条） |
| 网页重建+推送导出 | 通过（未分类显示"等待自动分析"；推送29条不含low；缺失发文单位显示"暂未识别"） |
| 生产库 | **零改动**（tests断言+只读连接双重验证） |

发文单位回填（确定性，无LLM）：scanned=50 issuer_filled=48 dept_links=140；
`#56` 错误切割已修正为 `工业和信息化部办公厅`；`#12` 不再误切标题句子；
`#8` 八部门联合发文正确拆出全部机关。

人工审核JSONL：`data/enrich_trial/enrichment_audit_sample.jsonl`（39条，
含空白 auditor_relevance/domains/tags/issuer/notes 字段）。

---

## 四、测试

- 新增 `tests/test_enrichment_v12.py`：**48个用例全绿**——LLM结构14例
  （缺字段/非法枚举/主域不在domains/evidence不在正文/省略号拼接/注入文本/
  裸引号/超时429 500/空content）；标签4例；发文单位10例；流水线14例
  （新增优先/积压继续/limit与max-cost停止/断点恢复/无Key降级/单条失败不
  阻塞/不重复付费/low保留/非政策排除留审计/生产库未动/幂等）；迁移2例。
- 回归：`tests/test_remediation.py` 75通过（1处旧测试改为显式列名），
  `test_metadata_v11.py` 等全部通过；全离线套件 229 passed。

---

## 五、新旧字段统计对比（生产前 vs 副本后，同为730条）

| 字段 | 生产（前） | 副本（后，39条富化+50条issuer回填） |
|---|---|---|
| summary | 0 | 39 |
| primary_domain | 0 | 39 |
| tags关联政策 | 0 | 28 |
| issuer_names | 77 | 102 |
| policy_departments关联 | 26 | 71（含来源/置信度/证据） |

---

## 六、状态如实划分

**已实现并通过离线测试**：全部代码/配置/迁移/测试（48+回归）。
**已通过真实LLM小样本**：39条GLM真实调用，evidence/标签/结构100%通过
程序化校验（不宣称"准确率100%"——相关性判断合理性待人工审核）。
**仅存在代码但尚未运行**：daily完整流水线的新顺序（下次12:00任务自动生效）；
飞书真实发送（本轮只验证卡片构造与导出）。
**等待人工审核**：`data/enrich_trial/enrichment_audit_sample.jsonl` 39条。
**尚未解决**：
1. 19条http_failed来自思考token修复前的调用（修复后0失败），生产首跑时
   会自动重试；
2. 回填只处理了前50条（LIMIT），其余680条需后续批次；
3. 45地区中2个未覆盖（甘肃、合肥）系来源验证问题，与本轮无关，保持现状。

---

## 七、生产积压处理建议（按序执行，均断点安全）

```bash
# 1. 先在副本上人工抽验（已提供39条审核JSONL）

# 2. 生产库确定性发文单位回填（免费，先跑）
python -m src.cli enrich --db data/policies_live.db --backfill-issuers

# 3. 小批量试跑富化（20条，费用上限1元）
python -m src.cli enrich --db data/policies_live.db --limit 20 --max-cost 1 \
  --rebuild-site --export-push data/daily_reports/enrich-push.json

# 4. 确认正常后分批消化积压（每批100条/5元，可重复执行到清空；
#    按0.01元/条估算，全部约370条可用正文≈4元）
python -m src.cli enrich --db data/policies_live.db --limit 100 --max-cost 5 \
  --rebuild-site --export-push data/daily_reports/enrich-push.json

# 5. 之后每日12:00任务自动运行（新增20条/日富化+回填+网页+推送）
```

注意：fetch_pending 294条无正文，需先由daily的抓取队列补正文后再富化；
review_pending 153条中正文不完整的会保持needs_review语义，不会丢。
