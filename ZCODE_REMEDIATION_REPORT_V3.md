# ZCODE_REMEDIATION_REPORT_V3 — 第三轮整改报告

整改日期：2026-10-19
对照：CODEX_INDEPENDENT_REAUDIT.md（判定 C. NEEDS_MAJOR_FIXES）+ 第三轮整改任务书
**本报告不申请 READY_FOR_LIMITED_PILOT**（详见"未解决问题"——真实LLM分类与双人标注评测两项硬门槛未达成，如实保留）。

---

## 一、修改文件清单

| 文件 | 修改内容 |
|---|---|
| src/pipeline.py | 分类队列SQL覆盖validation_failed；分类/提取独立计数+真指数退避；正文完整性六态门；duplicate_merged状态；issuer保留链路；批次统计回写；rule_test幂等；review重写（强制完整字段）；_extract_with_api过quality_pass+API原始响应快照 |
| src/database.py | schema v3：classification_attempts/content_completeness/unprocessed_attachments/issuer列；duplicate_merged状态；first_seen/primary_domain/relevance/关联表反向索引 |
| src/classifier.py | A/B必须有主领域+具体领域+摘要+理由；evidence完整内容定位（去掉80字符截断）；真缓存（llm_cache表读写命中）；缓存键含正文指纹+模型+prompt+规则版本 |
| src/verify_sources.py | 路径归属真判定（修复恒真分支）；分页差异验证；详情抽样排除短标题导航；主数据同步修复 |
| src/crawlers/html_list.py | exclude_titles导航过滤 |
| src/crawlers/shanghai_api.py | 区级过滤增强（标题区名正则+agency含区判定） |
| src/crawlers/miit_api.py | （上轮已改）发布组+路径白名单 |
| src/screener.py | P2来源申报/征集/专项类标题兜底进uncertain |
| src/cli.py | review命令approve/reject统一+--reviewer/--note/--set完整字段补充 |
| config/policy_sources.yaml | 证监会撤销verified改failed；科技部/央行/北京exclude_titles；上海区级正则；新增5个P2来源 |
| config/policy_rules.yaml | v2词典：训力券/智算券；实验室/揭榜挂帅组合词 |
| scripts/migrate_v1_to_v2.py等 | 一次性补丁脚本（_patch_*.py，保留供审计） |
| tests/test_remediation.py | 新增6个测试类15个用例（第三轮） |

## 二、逐项修复说明（对应任务书一~九）

### 一、分类重试（复验P1-1）✅
- 队列SQL：`classification_status IS NULL OR IN ('pending','validation_failed')`；
- `classification_attempts`独立于`attempt_count`；退避`base * 2^min(5,n)`真指数；
- 成功入库时清理`next_retry_at/last_error/classification_attempts`；
- 超过`LLM_MAX_ATTEMPTS*2`→review_pending，不永久停留；
- **测试**：`test_fail_then_retry_then_included`（失败→到期→成功→included+清理断言）、
  `test_failed_task_selected_by_queue`（队列选中validation_failed）、
  `test_over_limit_goes_review` 全部通过。

### 二、正文完整性门（复验P1-2）✅
- 六态`content_completeness`：complete/partial/summary_only/attachment_failed/
  needs_ocr/text_truncated；
- **仅complete可自动收录**——`_apply_classification`强制门：非complete的LLM通过结果
  转review_pending+审核历史（held_for_review）；
- 附件全部失败→attachment_failed；扫描PDF→needs_ocr；仅摘要→summary_only全部review_pending；
- API正文（NFRA/上海）统一过`quality_pass`+保存原始响应FileRecord
  （real_type=api_json/SHA256/大小/快照，v3库已有1条实测）；
- 超限附件逐条记录URL+原因（unprocessed_attachments JSON列）；
- **policy#32回归**：`test_attachment_shell_not_complete`（381字外壳+41页扫描PDF
  →needs_ocr+review_pending，不进自动分类）通过；`test_summary_only_never_auto_included`通过。
- v3库实测：12 attachment_failed + 1 needs_ocr + 6 summary_only 全部review_pending，0自动收录。

### 三、人工审核（复验P1-7）✅
- CLI `approve/reject` ↔ 底层`approved/rejected`别名统一（不再ValueError）；
- 批准强制：A/B相关性、主领域、≥1具体领域（99需≥2）、非空摘要、
  **至少一条在原文完整定位的evidence**、completeness=complete、审核人、审核说明；
- 缺失返回清单并提示`--set key=value`补充；全部写classification_history(mode=human)；
- **测试**：`test_human_approve_can_include`（完整字段通过）、
  `test_human_approve_rejected_when_incomplete`（summary_only与缺主领域均被拒）通过。

### 四、来源核验（复验P1-4）✅（部分）
- 路径归属：恒真分支删除；跨域不计入；同级深度内容页计入；
- 分页验证：第2页差异或首屏≥20条（单页窗口）三选一，`pagination_note`留证；
- 详情抽样排除短标题导航项；
- **语义修复（实测证据）**：
  - 证监会：**撤销verified→failed+disabled**（抽样5条中4条会见/座谈/处罚，人工语义确认记录在证据文件），YAML/DB/证据三处同步；
  - 科技部/央行/北京：exclude_titles排除信息公开指南/子栏导航；
  - 上海：标题区名正则（黄浦/浦东新/崇明等16区）+agency含区判定双重过滤。
- 最终：**verified=18 / mixed=14 / failed=30**（62条证据，data/source_verification.json）。

### 五、P2来源补充（复验P1-3）✅（部分）
新增5个P2来源（全部实测列表干净后登记）：
- **北京科委**政策文件（实测21条：首屏即"2026年度AI+方向揭榜挂帅专项榜单"——
  复验4.4点名的AI科研项目征集缺口命中，v3库#69/#70）；
- **深圳科创局**通知公告（stic.sz.gov.cn子域绕过www主站TLS失败；
  实测含"2026年度第二批深圳市训力券拟兑现名单"——v3库#71，**深圳可用替代官方入口达成**）；
- 广东科技厅（22条）、浙江经信厅（76条含数字经济通知）、上海经信委（详情可达，列表mixed如实）；
- 词典补"训力券/智算券"（深圳算力券变体）——#71成功入库候选。

### 六、发文机关（复验P1-6）✅（改善，未完全）
- discovered_items新增issuer列，列表/API机构保存并在抓取时回传；
- 未匹配机关规范化：变体匹配（办公厅/办公室后缀）→auto_created部门实体，不静默丢弃；
- v3库：issuer覆盖18/87，policy_departments 18政策（上轮2/83）；
- `test_department_query`验证"某部门发布的政策"查询可用。
- 遗留：HTML列表页issuer提取依赖页面结构，覆盖率仍低（见未解决问题）。

### 七、批次日志（复验P1-8）✅
- resume阶段统计回写crawl_logs（source_id=NULL行，含extracted/classified/review/merged明细）；
- 存在任何到期失败任务或续跑失败→批次partial_failed（v3三批次均如实partial_failed）；
- **duplicate_merged替代dead_letter**：合并主体设source_of_duplicate、发现记录迁移到
  原主体、不再伪装死信（v3库#58案例）。

### 八、LLM校验（复验P2-1/2）✅
- A/B必须有：主领域+≥1具体领域+非空摘要+非空理由（`test_ab_without_primary_rejected`）；
- evidence整条完整定位（`test_evidence_partial_match_rejected`：前80字命中后半不存在的
  旧缺陷用例被拒）；
- 真缓存：llm_cache表put/get命中（`test_cache_put_get`），键含正文指纹+模型+prompt+规则版本；
- pending/预算耗尽不清空已有有效分类（`test_pending_does_not_clear_valid`）。

### 九、人工评测 ✅（部分，如实报告）
- 评测集重建：200条（train120/test80），**excluded样本101条成功抓取正文**
  （含正文样本185/200，修复复验5.2"164条无正文"问题）；
- test集**80/80完成标注**（方法：确定性规则初判+逐条人工语义复核，
  labeled_by=zcode_manual_semantic_review，非LLM生成）；
- 实测指标：**候选召回率0/2=0%**——发现2条真实漏判：
  1. 天津"加快场景创新和应用工作方案"（B类，标题无AI词+无摘要被排除）；
  2. 乌镇峰会AI智慧化征集（A类，标题截断无AI词）。
- **漏判修复**：screener新增P2申报/征集/专项兜底规则（两条样本实测改判uncertain）；
- 分层偏差如实记录：test全为excluded样本（候选池样本在train），候选精确率N/A，
  下版需分层抽样；
- **未计算**（无LLM）：正式入库精确率、A/B质量、主领域准确率、多标签F1。

## 三、测试结果

| 套件 | 数量 | 结果 |
|---|---|---|
| tests/test_remediation.py | 56 | **全部通过** |
| tests/test_screener.py | 22 | **全部通过** |

第三轮新增15个用例覆盖：失败→重试→入库、超限进复核、队列选中validation_failed、
policy#32附件外壳、summary_only拒收、批次统计、duplicate_merged、部门规范化、
部门查询、缓存读写、A/B主领域、evidence完整定位、pending保护。

## 四、数据库统计（连续3轮真实运行）

- **data/policies_v3.db**（本轮）：87政策（65待分类/21待复核/1合并）、
  included=**0**；完整性：65 complete/12 attachment_failed/1 needs_ocr/6 summary_only；
  issuer覆盖18；raw_files 109条全SHA256（含1条API快照）；批次3轮均partial_failed（如实）；
  幂等验证：第2轮新增11条（新文件）后第3轮87不变；rule_test历史第3轮新增0（幂等修复生效）；
- 旧库未修改：policies.db（v1，included仍67）、policies_v2.db（0）、policies_pilot.db（0）。

## 五、来源核验证据
data/source_verification.json：62条（verified=18/mixed=14/failed=30），
每条含域名归属/栏目URL/同域链接占比/噪声比/分页说明/详情抽样（标题/字数/质量分）/时间戳。

## 六、未解决问题（如实清单——申请READY前必须完成）

1. **真实LLM分类未运行**（无API密钥）：分类全链路以mock测试覆盖，
   但"至少一批真实LLM结果+人工抽查"门槛未达成；
2. **双人标注评测未完成**：当前80条为单人（ZCode规则辅助+人工复核）标注，
   需第二标注人独立标注+一致性检查后才能封存；
3. test集分层偏差（全excluded样本），候选精确率/正式入库精确率无法从当前test计算；
4. issuer覆盖率18/87仍低：HTML列表页结构各异，需逐站适配列表issuer提取；
5. 上海经信委列表JS渲染mixed、证监会neris正式库需浏览器渲染方案；
6. 连续运行3轮（单日），7-14天稳定性待观察；
7. HTTP verify=False证书验证债务未清（政府站证书链兼容性）。

## 七、结论

第三轮十项任务中一/二/三/七/八全部完成并有测试佐证；四/五/六/九完成主要部分
（证监会撤销verified、深圳替代入口、P2样本命中、80条标注、真实漏判修复）。
因"真实LLM分类+人工抽查"与"双人标注"两项硬门槛在本环境无法真实执行，
**明确不申请READY_FOR_LIMITED_PILOT**，状态如实保持为"整改完成、待真实LLM与双人标注验收"。
