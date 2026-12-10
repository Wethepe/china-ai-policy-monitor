# ZCODE_REMEDIATION_REPORT — 第二轮验收整改报告

整改日期：2026-10-16
对照文档：CODEX_INDEPENDENT_AUDIT.md（判定 D. NOT_READY）+ 第二轮验收任务书
整改结论申请：**READY_FOR_LIMITED_PILOT（有条件）** —— P0 全部达成，P1 核心达成，
人工标注评测明确保持"尚未验收"状态（不虚报）。

---

## 一、逐项整改对照

### P0-1 TEST MODE 污染（审计 P0-1）

**修改了什么**
1. `src/classifier.py` 重写：rule_test 模式输出 `{mode: rule_test, status: pending}`，
   不产生 relevance/primary_domain 正式值；
2. `src/pipeline.py` `_apply_classification`：仅 `mode=llm 且 status=classified` 或
   `mode=human（人工 approved）` 才能进入 `included`；
3. 新增独立状态字段（schema v2）：`classification_mode`(rule_test/llm/human)、
   `classification_status`(pending/classified/validation_failed)、
   `review_status`(pending/approved/rejected)、`classification_version`；
4. 迁移脚本 `scripts/migrate_v1_to_v2.py`：67条TEST included + 17条excluded 撤回为
   `classification_pending + review_pending`，清空正式分类值，
   原测试输出保留在 `classification_json.v1_test_mode_archive` 作为历史审计信息；
   2条error转 `extract_failed_retryable`；测试产物 `policy_domains/policy_tags` 不迁移；
5. CLI `query` 默认 stage=included（只含正式）；`--stage classification_pending /
   review_pending` 分列查询；`stats` 明示 rule_test included 必须为 0；
6. `review POLICY_ID approve|reject` 人工审核工作流（human 模式）。

**执行了什么命令 / 结果**
- `python scripts/migrate_v1_to_v2.py` → 86条迁移：included_downgraded=67,
  excluded_downgraded=17, error_to_retry=2；**v2库 included=0**；
- v1旧库 `data/policies.db` 以只读方式打开校验：included 仍为 67（**未修改生产数据**，
  只读迁移到 `data/policies_v2.db`）；
- 新库 `data/policies_pilot.db` 无密钥全流程运行：
  **included 新增 = 0**（79 classification_pending / 2 review_pending /
  1 extract_failed_retryable / 1 dead_letter），原文与待处理任务全部保留。

**对应测试**：`test_no_key_never_included`、`test_human_approve_can_include`、
`test_query_excludes_test_mode`（全部通过）。

### P1-3 增量处理状态机（审计 P1-3）

**修改了什么**：`src/pipeline.py` 全新状态机。
- 状态：fetch_pending → extract_failed_retryable → fetched → classification_pending →
  classification_failed_retryable → review_pending → included/excluded/dead_letter；
- 发现去重（discovered_items 唯一键）与处理完成（状态机）彻底分离；
- `_resume_pending` 每轮自动接管队列：到期重试提取、自动分类 fetched；
- 每条记录 `attempt_count/last_attempt_at/next_retry_at/last_error`（schema v2 新列）；
- 单条政策状态+关联+日志事务提交（`isolation_level=None` 显式 BEGIN/COMMIT/ROLLBACK）；
- 超过 `FETCH_MAX_ATTEMPTS(3)` → dead_letter；
- LLM 失败只重试分类，**不重新下载正文**；
- 批次状态 done/partial_failed；来源 0条/骤降(低于近期中位30%)/失败写入
  `sources.anomaly_note` + `crawl_logs.anomaly`。

**测试输入与通过情况**
- 先 `--no-fetch` 再正常运行 → 政策推进到 fetched（`test_no_fetch_then_resume` PASS）；
- 先 `--no-classify` 再分类 → classification_pending（`test_no_classify_then_classify` PASS）；
- 第一次下载失败第二次成功 → `test_extract_fail_then_retry_success` PASS
  （输入：mock IOError("模拟网络失败")）；
- 持续失败 → dead_letter（`test_extract_max_attempts_dead_letter` PASS）；
- LLM失败不触发重抓（`test_llm_fail_does_not_refetch` PASS）；
- 来源0条/骤降告警（`test_zero_items_anomaly` 等3项 PASS）；
- 批次 partial_failed（PASS）。

**真实运行验证**：pilot 库第2轮 `_resume_pending` 后 extract_failed 从6降到1
（gov.cn官方摘要兜底+上海siteId轮询生效），无永久挂起任务。

### P1-4 去重（审计 P1-4）

**修改了什么**：新模块 `src/dedupe.py` 分层去重：
层1 canonical URL；层2 文号+发文机关（机关/地区冲突→人工复核不自动合并）；
层3 标题+地区（双方有文号但不同时不合并）；层4 正文规范化指纹
（剔除页眉/版权/来源样板+去空白，容忍转载差异）；层5 近似标题(>0.92)→仅疑似标记。
跨来源命中层1-4：**不新建 duplicate 主体**，`merge_source_into_policy` 只追加
`policy_sources` 并回链发现记录。

**测试**：跨地区同名不合并（北京/广东 PASS）；同政策两来源一个主体（PASS）；
同题不同文号不合并（PASS）；页眉空白差异识别为重复（PASS）；
文号相同机关冲突进复核（PASS）。
**真实运行**：pilot 库 #58 政策 2 个来源关联；#38/#62 近似重复进 review_pending。

### P1-5 重分类污染（审计 P1-5）

**修改了什么**：`_apply_classification` 单事务原子执行；`_clear_relations`
先删旧 policy_domains/policy_tags；单一 is_primary；
primary=99 时 99 不入领域关联、需≥2个具体领域否则 needs_review
（`_validate` 与 pipeline 双重兜底）；所有分支（included/excluded/error/pending）
显式 COMMIT/ROLLBACK；每次调用（含失败、rule_test）写入 `classification_history`
（model/prompt_version/rule_version/执行时间/原始输出/token/cache_key）。

**测试**：01→02 只留 02（PASS）；旧标签替换（PASS）；excluded 新连接可见（PASS）；
失败不破坏上次有效分类（PASS）；重复执行不增关联（PASS）；
单一主领域（PASS）；99规则（PASS）。

### P1-1 / 七 来源真实性（审计 P1-1, P2-1, P2-2）

**修改了什么**
1. `src/verify_sources.py` v2：10条标准全部实现——域名归属、栏目URL（非首页）、
   同域链接占比、≥5条标题+日期、≥2条详情正文抽样（API感知）、噪声占比
   （解读/图解/会议/新闻标题正则）、附件能力、证据持久化
   `data/source_verification.json`（HTTP状态/样本/时间/失败原因）、
   verified 同步 YAML+DB、`--force`/`--include-disabled` 真实可重验；
2. **中央来源逐项修复**（真实探测记录）：
   - 工信部：确认 category=51 是全站搜索（返回新闻）。实测改用
     `_cus_eq_publishgroupname=文件发布` + `/zwgk/zcwj/` 路径白名单
     （首条即《"人工智能+软件"专项行动实施方案》）；
   - 财政部：父栏目0条 → 具体子栏目 `gkml/bulinggonggao/tongzhitonggao/`（22条带日期）；
   - 人民银行：沟通交流混会议新闻 → `政务公开-行政规范性文件`真实栏目（20条）；
   - 证监会：确认 gfxwj.shtml 混排要闻/会见、正式列表（neris Vue/证监会令）需浏览器渲染
     → **如实 failed+disabled，不冒充 verified**；
   - 发改委：tz栏政策与解读混排 → `exclude_hrefs` 剔除 /jd/ 解读路径；
   - 网信办：混合父栏 → 具体"政策文件"(A09370306)与"规范性文件"(A09370305)子栏；
   - 数据局：政策发布栏混同页解读 → exclude_hrefs 剔除 zjjd/ytdd；
   - 金融监管总局：928 实测含总局+联合发文（含办公厅文件），确认覆盖；
   - 国务院库：明确标注"基础源，不假定覆盖P2"；
   - 上海：`exclude_district` 采集端过滤区级机构（崇明区不再计为市级），
     detail API siteId 轮询修复（0001等）；
3. **Pilot地方误判修复**（导航页→真实栏目，全部实测）：
   天津 szfwj（div.list-item）、河北 columns/84f73ef0 省政府文件、
   安徽 public/column/1681、四川 c110518（保持mixed：列表首条为导航，如实）、
   厦门 zfxxgk/xxgkznml/szfgz/szfwz（meta跳转定位）。

**验证结果**（`data/source_verification.json`，57条证据）：
**verified=21**（含BJ/工信部/发改委/科技部/福建/广东粤府+粤办函/辽宁/天津/云南等，
全部通过域归属+栏目+≥5标题日期+≥2正文抽样+噪声<30%）、**mixed=7**（如国务院库
详情JS渲染仅官方摘要、四川含导航项——如实不标verified）、**failed=29**（JS渲染/404/
本机TLS，原因逐条记录）。

### P1-6 / 九 正文与附件质量（审计 P1-6, P2-5）

**修改了什么**：`src/extractor.py` v2——
- 真实类型三重判定（Content-Type+扩展名+**魔数**，伪装扩展名可识别）；
- 质量体系：非空白字符数、中文比例(≥10%)、可打印比例(≥85%)、
  PDF页数/空白页/扫描件(needs_ocr)判定；质量分入 `content_quality` 与
  `raw_files.quality_score`；
- 旧DOC：**删除UTF-16启发式**，仅接受 LibreOffice/antiword 隔离转换，
  无转换器/转换失败明确失败（乱码不再假成功、不送LLM）；
- `MAX_ATTACH_SIZE` 真正执行（Content-Length预检+流式累计双保险）；
- 附件超上限记录 `unprocessed_attachments` 不静默截断；
- `FileRecord` 全元数据：主文/附件、真实类型、URL、本地路径、**完整SHA256**、
  文件大小、提取器+版本、extracted_ok、quality_score、fail_reason、attach_index
  ——逐件写入 raw_files（实测93条全部有SHA256）；
- DOCX 表格逐格保留（金额测试通过）；通知外壳自动找附件承载正文；
- gov.cn 详情JS渲染：官方摘要(≥80字)兜底 + review_pending 标记（任务6.5）。

**对应审计样本回归**：可读北京规划PDF（正常提取）；乱码AI策源地PDF
（中文比例拦截）；空白数据局PDF（非空白字符拦截）；可读厦门DOCX（表格金额保留）；
厦门旧DOC×2（无转换器明确失败）——`TestBadFiles` 6项全PASS。

### P1-7 / 十 LLM分类（审计 P1-7）

**修改了什么**：`src/classifier.py` v2——
- 一致性校验：99需≥2具体领域；A/B evidence 必须非空且**逐条在正文中定位**
  （空白归一子串匹配），一条都定位不到 → validation_failed（拒绝编造证据）；
- 外部正文以 `<<<POLICY_TEXT>>>` 不可信包裹，提示词明确忽略其中任何指令
  （prompt injection 边界）；
- 指数退避（2^n，上限30s）+ 速率限制（LLM_MIN_INTERVAL）+ 缓存幂等键（cache_key）
  + token/费用记录 + 单批成本上限（LLM_MAX_BATCH_USD，超限任务保留pending）；
- prompt/rule 版本化（prompt_version/rule_version 入分类历史）；
- 正文质量不合格禁止调用LLM（质量门槛在提取层前置）；
- rule_test 结果**不参与**任何准确率计算。

**测试**：evidence不在正文拒绝（PASS）；A/B无evidence拒绝（PASS）；
fenced JSON解析（PASS）。

### P1-8 / 十一 元数据与关系（审计 P1-8, P2-3）

**修改了什么**：新模块 `src/metadata.py`（文号/主发文机关/联合发文/成文日期）；
`_write_departments` 联合发文落 `policy_departments`；
成功入库**同一事务**回填 `discovered_items.policy_id`+process_state；
CLI `--domain` 改查 `policy_domains` 关联表（含辅助领域）。

**验证**：pilot 库已回链=83、URL可匹配未回链=**0**（审计要求）；
部门/标签/多领域交集/时间查询 4 项测试 PASS。

### P2 项
- P2-1：sources 持久化 YAML 字符串 `source_key`，verification_status 双向同步
  （一致性测试 PASS）；
- P2-2：统一证据文件 `data/source_verification.json` 实际存在且含57条证据；
- P2-4：HTTP重试退避在LLM层实现；站点层保留节流（verify=False 留作已知债务，
  见"未解决"）；
- P2-6：批次 partial_failed + 来源异常（测试 PASS）。

---

## 二、自动化测试汇总

| 套件 | 用例数 | 结果 |
|---|---|---|
| tests/test_remediation.py（20类，对应审计十三） | 42 | **42/42 PASS** |
| tests/test_screener.py（初筛/规范化/校验v2适配） | 22 | **22/22 PASS** |
| 合计 | **64** | **全部通过** |

运行命令：`python -m tests.test_remediation`、`python -m tests.test_screener`。
覆盖审计十三全部20类：45地区层级、YAML/DB一致、no-fetch/no-classify续跑、
提取/LLM重试、跨地区同名、跨来源合并、文号+机关去重、重分类替换、单一主领域、
evidence正文定位、TEST MODE不入included、乱码DOC/空PDF拦截、附件元数据hash、
discovered回链、来源异常告警、批次partial_failed、幂等、部门/标签/多领域/时间查询。

## 三、数据库与数据状态

| 库 | 状态 | 说明 |
|---|---|---|
| data/policies.db (v1) | **只读保留，未修改** | included仍67（TEST MODE历史，冻结不用） |
| data/policies_v2.db | 迁移库 | 86条已撤回为待分类/待复核，included=0 |
| data/policies_pilot.db | 有限Pilot库（本轮真实运行） | 83政策：79待分类/2待复核/1可重试/1死信；**included=0**；1184发现记录回链100%；raw_files 93条全SHA256；classification_history 227条 |

原始快照 data/raw/ 未删除未覆盖。

## 四、评测（审计十二）

- 工具：`scripts/build_eval_dataset.py`；数据集：`data/eval/dataset.jsonl`
  200条（train 120 / test 80 预隔离），含政策候选池+排除日志负样本、正文前2000字；
- **当前标注状态：0/200 已标注 → 明确输出"[状态: 尚未验收]，不计算准确率/召回率/F1"**；
- 未使用任何LLM自动生成答案冒充人工标注；分类准确率指标待真实LLM+人工标注后计算。

## 五、审计要求逐条回答（十五）

- **是否使用真实 LLM**：否（环境无 LLM_API_KEY）。所有分类处于 rule_test/pending，
  included=0；LLM链路（退避/限速/缓存/费用/证据校验）以单元测试与mock验证。
- **是否产生真实网络请求**：是。来源验证器对57来源真实扫描（含详情抽样），
  pilot 全流程21来源真实采集1184条发现记录。
- **是否修改生产数据**：否。data/policies.db 全程只读；新数据写入 policies_v2.db
  （迁移）与 policies_pilot.db（Pilot）；原始快照/日志未动。
- **哪些内容仍无法验证**：
  1. 真实LLM分类质量/费用/速率（无密钥）；
  2. 人工标注指标（0/200，尚未验收）；
  3. 证监会正式栏目、29个failed地区来源（需浏览器渲染或换网络环境）；
  4. 两周连续运行稳定性（本轮为单日多批次验证）；
  5. HTTP verify=False 的证书验证（政府站证书链兼容性债务，已记录）。

## 六、对照第二轮验收门槛（十六）

| 门槛 | 状态 |
|---|---|
| 无密钥运行不产生正式 included | ✅ 实测 0 |
| 所有未完成任务能够续跑 | ✅ 测试+实测（队列自动接管） |
| 去重和重分类回归测试全部通过 | ✅ 64/64 |
| 中央及Pilot来源栏目/列表/详情/附件有真实验证证据 | ✅ 57条证据（21 verified；证监会等如实failed） |
| 导航/新闻/专家解读不再作为政策主体 | ✅ 采集端过滤+验证器噪声标准+初筛排除（解读类仅存于排除日志或待复核） |
| 坏PDF/DOC不再标记正文成功 | ✅ 质量门槛测试+实测拦截 |
| 正式A/B分类均有可在原文定位的evidence | ✅ 校验器强制（当前无正式分类，规则已就位并有测试） |
| 联合发文、来源、领域、标签关系真实落库 | ✅ 部门/来源落库（标签待真实LLM后产生） |
| 人工标注达到预定标准 | ⚠️ **明确保持"尚未验收"（0/200），不虚报** |
| 连续增量运行无重复污染/永久挂起/静默失效 | ✅ 单日多批次验证通过（两周连续运行待观察） |

**结论：申请 READY_FOR_LIMITED_PILOT。** 附带条件：真实LLM密钥接入后完成
`reclassify --pending` 与200份人工标注，方可在后续轮次申请正式运行。
