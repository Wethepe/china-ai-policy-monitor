# 中国人工智能产业政策监控系统——第二轮独立技术复验报告

复验日期：2026-10-19  
复验对象：ZCode 在首次独立审计后的整改版本  
复验依据：原始项目任务书、`CODEX_INDEPENDENT_AUDIT.md`、当前代码/配置/数据库/日志/测试、有限低频官方站点访问  
复验方式：只读代码与数据审查；自动化测试；临时数据库缺陷复现；中央与 Pilot 来源低频访问；未修改项目源代码和现有数据库

## 1. 执行摘要

### 最终结论

**C. NEEDS_MAJOR_FIXES**

本轮相较首次审计有实质改善，但尚不满足 `READY_FOR_LIMITED_PILOT`：

- 已修复首次审计最严重的 TEST MODE 污染。无 LLM 密钥时，规则结果不再写成正式 A/B 政策；`data/policies_pilot.db` 的正式 `included` 为 0。
- 新增了 v2 状态字段、分类历史、原始文件质量字段、来源证据文件和 42 个整改测试；全部 64 个测试可复现通过。
- Pilot 已真实发现 1,184 条列表记录，形成 83 个政策候选主体；HTML、部分 PDF 与附件提取确实运行过。
- 但是，当前没有任何一条经真实 LLM 或完整人工流程验收的正式政策；200 条评测集 0 条人工标注，不能给出分类准确率、召回率或多标签质量结论。
- 分类失败重试队列存在确定性 SQL 缺陷，失败任务不会被重新处理。
- 正文不完整、核心附件解析失败、仅有官方摘要的记录仍可进入分类并最终正式收录；API 正文路径还绕过质量检查与主文快照保存。
- 57 条来源中仅 21 条启用；45 个地方监控地区中，只有 10 个地区存在启用来源，只有 7 个地区存在“启用且标记 verified”的来源。地方 P2 来源为 0，重要项目申报、专项资金和部门通知存在已证实的覆盖缺口。
- 来源核验器会把同域任意路径判为路径匹配，未实现其文档所称的分页核验；证监会新闻/会议列表实际被错误标为 `verified`。
- 发文机关关系只覆盖 83 个候选中的 2 个，无法支撑按发布部门查询；运行日志的 `included/failed` 计数不反映后续提取与分类结果。

因此，这套系统目前可作为“整改开发和离线试验底座”，但**不能作为中国 AI 产业政策的可信长期监控数据源，也不应进入无人值守有限 Pilot**。

### 对用户最关心的五个问题的回答

1. **覆盖是否可靠？——不可靠。** 45 地区均已登记，但只有 10 个地方地区有启用来源、7 个有启用且标记已验证来源；深圳 Pilot 来源仍失败。地方来源几乎全是 P1，地方 P2 通知/申报/资金栏目未覆盖。
2. **会不会系统性漏抓？——会。** 通用 HTML 来源不提供摘要，初筛通常只看标题；被排除记录不抓正文。数据库中未发现多份官方部门站已发布的 AI 专项申报/措施，且本地没有人工标注召回率证据。
3. **会不会收录无关文件？——仍有明显风险。** 科技部、人民银行、北京列表仍混入导航；证监会配置页返回会见、座谈会和新闻，却被核验器标为 verified；上海区级政策过滤不完整。
4. **分类是否真实反映内容？——无法验收。** 真实 LLM 未运行，正式政策为 0；验证器允许 A/B 结果没有主领域，摘要兜底或附件缺失的正文也可能被正式分类。
5. **能否长期稳定积累？——目前不能。** 分类失败重试失效、人工审核 CLI 失效、日志统计与真实任务状态脱节，且来源和附件完整性状态不能可靠阻止错误入库。

## 2. 本轮复验范围与环境

- 当前默认数据库：`data/policies_v2.db`
- ZCode 的真实 Pilot 数据库：`data/policies_pilot.db`
- 历史 v1 数据库：`data/policies.db`（只读检查，未修改）
- LLM：环境中无 `LLM_API_KEY`，未进行付费调用
- 网络：首次沙箱访问因本地代理失败；经授权后对 18 个中央/Pilot 配置来源逐一执行一页低频只读扫描
- 临时测试：使用系统临时目录创建隔离 SQLite 数据库，退出后自动删除

## 3. 复验后功能验收矩阵

| 功能 | 状态 | 实际证据 | 主要问题 |
|---|---|---|---|
| 45 地区主数据 | PASS | `regions.yaml` 含 CN+45 地方；31 省、14 市，代码测试通过 | 登记不等于来源覆盖 |
| 中央来源登记 | PARTIAL | 10 类中央机构、11 条来源记录；当前 11/11 机械返回列表 | 证监会来源语义错误；部分列表含导航；国务院库不能替代 P2 |
| 地方来源登记 | PARTIAL | 45 地区均至少登记一条来源 | 仅 10 地区有启用来源；仅 7 地区启用且标记 verified |
| P1/P2/P3 来源体系 | FAIL | 57 来源中 P1=55、P2=2、P3=0 | 两条 P2 都是中央来源；地方专项通知和申报渠道为空 |
| 来源真实性核验 | PARTIAL | `source_verification.json` 有 57 条记录；当前抽查 17/18 能返回列表 | 核验算法存在误判；配置和整改报告对证监会状态自相矛盾 |
| 增量发现 | PARTIAL | Pilot 两批次 1,184 条发现，第二批 `items_new=0` | 每次仍重扫大列表；分页真实性未核验；发现状态与政策状态不同步 |
| 三档初筛 | PARTIAL | candidate=20、uncertain=63、excluded=1,101；保留原因 | HTML 来源没有摘要；excluded 不抓正文；召回率未标注评估 |
| 五领域词典/组合规则 | PARTIAL | 配置化五领域强/组合/弱规则；22 个旧测试通过 | 部分词过宽；标题无信号且无摘要时仍可能系统漏抓 |
| HTML 正文提取 | PARTIAL | Pilot 主 HTML 80 条，73 条质量通过 | 通用最大容器仍可能含导航；API 路径另行绕过质量门槛 |
| PDF/DOC/DOCX 与附件 | PARTIAL | PDF/DOCX 质量门槛与哈希已实现；坏文件测试通过 | 核心附件失败仍不阻断分类；无 OCR；遗漏附件数未持久化；旧 DOC 依赖外部转换器 |
| 原始证据保存 | PARTIAL | Pilot 93 条 `raw_files` 均有 SHA256 | 上海 API 主正文无 `raw_files`；v2 迁移库 83 条旧记录仍无哈希 |
| LLM JSON/证据校验 | PARTIAL | 结构校验、证据定位单测通过 | 真实模型未验证；A/B 可缺主领域；所谓缓存只有 key、没有缓存读取/复用 |
| LLM 失败重试 | FAIL | 隔离测试复现失败任务队列不处理 | `classification_status='validation_failed'` 被查询条件排除 |
| TEST MODE 隔离 | PASS | Pilot included=0；64 测试中的无密钥隔离用例通过 | rule_test 每轮重复写历史，产生无意义重复处理 |
| 人工审核 | FAIL | CLI 仅允许 `approve/reject`，实现只接受 `approved/rejected` | CLI 实际抛 `ValueError`；底层批准也不要求领域/证据/正文完整性 |
| 多领域/标签 | UNVERIFIED | 关系表和原子替换单测存在 | Pilot 正式领域、标签均为 0；没有真实分类结果可验收 |
| 发文机关/联合发文 | FAIL | Pilot 仅 2 个政策有 `policy_departments` 关系 | 列表页 issuer 在进入抓取时丢失；绝大多数无法按发文机关查询 |
| 去重与多来源 | PARTIAL | 跨地区同名、同题不同文号等单测通过；policy#58 有两个来源 | 内容去重保留 `dead_letter` 假失败主体；未设置 `source_of_duplicate`；日志统计失真 |
| SQLite 完整性 | PASS | 两个 v2 库 `integrity_check=ok`、`foreign_key_check=0` | 数据完整不代表业务正确 |
| 数据库查询扩展性 | PARTIAL | 地区、领域、标签、来源等关系结构存在 | 正式数据为空；机关关系严重缺失；缺少 first_seen/relevance/primary_domain 等常用索引 |
| 运行日志与异常 | FAIL | 有 batch/log/anomaly 字段 | Pilot 有失败/死信状态，`crawl_logs.failed` 总和仍为 0；两批都记 done |
| 定时运行 | UNVERIFIED | CLI 有每日 08:00 前台调度，requirements 含 schedule | 未验证长期运行、进程守护、重启恢复与两周稳定性 |
| 自动化测试 | PARTIAL | `unittest discover` 64/64 通过 | 大量 mock；没有真实 LLM、真实附件闭环、核验器语义准确率和长期运行测试 |
| 人工标注评测 | FAIL | `dataset.jsonl` 200 条、train/test 已分 | 0/200 标注；164 个 excluded 样本无正文，无法计算可靠候选召回率 |
| Web/飞书/评分等 | N/A | 本阶段明确不要求 | 未将其视为缺陷 |

## 4. 官方来源与地区覆盖复验

### 4.1 地区状态必须分开统计

| 状态 | 实际数量 | 说明 |
|---|---:|---|
| 地区已登记 | 45/45 | 配置完整，层级和父级关系通过测试 |
| 地区已找到至少一个来源 | 45/45 | 仅说明 YAML 有来源行 |
| 地区至少一个来源标记 verified | 11/45 | 包含已禁用来源 |
| 地区至少一个来源已启用 | 10/45 | 广东有两条启用来源，因此地方启用来源共 11 条 |
| 地区至少一个来源“启用且 verified” | 7/45 | 不能以 45 条配置冒充真实采集覆盖率 |
| Pilot 数据库实际产生候选政策的地方地区 | 8/45 | BJ、JS、ZJ、GD、TJ、AH、SC、SH；厦门发现列表但候选为 0 |

地区名称、代码和市级父级关系未发现新的错误；但上海统一平台仍发现黄浦区、浦东新区、崇明区等区级文件。当前过滤正则只识别部分“区人民政府/区某局”表达，不能识别“黄浦区关于……”等标题。若标题含 AI 强触发词，会被作为上海市级政策候选保存。

### 4.2 来源状态总表

| 统计项 | 结果 |
|---|---:|
| 已登记来源 | 57 |
| 配置标记 verified | 21 |
| 配置标记 mixed | 7 |
| 配置标记 failed | 29 |
| 启用来源 | 21 |
| 本轮中央+Pilot 实际访问 | 18 |
| 本轮机械返回非空列表 | 17 |
| 本轮访问失败 | 1（深圳 TLS `BAD_ECPOINT`） |
| 既有证据中上述 18 条 `detail_ge2=true` | 15 |
| 能否确认 57 条均可持续采集 | 不能；29 条 failed，且本轮只抽查中央+Pilot |

### 4.3 当前在线抽查的重要发现

- 工信部修复有效：当前返回“人工智能+软件”等正式文件，不再是全站新闻结果。
- 发改委、国家数据局、网信办、金融监管总局等能返回政策列表。
- 证监会配置 `CN-CSRC-GFXWJ` 当前返回 156 条，前两条分别是主席会见和专家座谈会；`source_verification.json` 却将其标为 verified。配置备注又写明它应当 failed+disabled，状态和证据明显矛盾。
- 科技部配置首批样本含“政府信息公开指南/制度/法定主动公开内容”等导航项，仍不应标为纯净 verified。
- 人民银行配置首批样本含官网导航和信息公开指南，仍存在栏目容器过宽问题。
- 北京列表首条为“市政府办公厅文件”导航入口；上海列表仍出现黄浦区文件。
- 深圳配置继续因 TLS 错误失败，Pilot 六地并未全部打通。

来源核验器本身有两个确定性缺陷：

1. `src/verify_sources.py:81-92` 的同路径计算中，只要链接同域且 URL 非空，内部 `or urlparse(u).netloc != ""` 就恒为真。隔离测试用 `/policy/list.html` 对 `/news/a.html`、`/about/b.html` 得到 `path_ratio=1.0`。
2. 文件顶部声称验证分页，但 `verify_source()` 没有执行第二页差异检查，也没有生成分页布尔证据。所谓“全部标准通过”并不包含分页。

### 4.4 已证实的 P2 覆盖缺口

配置中只有 2 个 P2 来源，且都在中央；45 个地方地区没有任何地方 P2 部门来源。官方网页可找到而 Pilot 数据库没有发现的例子包括：

- [北京市科委征集北京市重点实验室科研项目的通知](https://kw.beijing.gov.cn/zwgk/zcwj/202608/t20260813_4821471.html)，明确含人工智能、AI4S、科研智能体和项目申报。
- [深圳市科技创新局转发“新一代人工智能”国家科技重大专项 2026 年项目申报指南的通知](https://stic.sz.gov.cn/gkmlpt/content/12/12882/post_12882152.html)。
- [上海市经信委进一步推动“AI+制造”若干措施](https://sheitc.sh.gov.cn/cyfz/20260717/7986191fa75f49a698259f01c829df52.html)。
- [上海市“人工智能+”及科学智能“百团百项”项目申报通知](https://www.sheitc.sh.gov.cn/cyfz/20260509/de819b5e109141aa898ead1a55e5aa49.html)。

对 `policies_pilot.db.discovered_items` 查询上述关键词，结果均为 0。不能据此断言统一政策库永不收录这些文件，但它证明当前“只依赖地方政府统一 P1 页面”的实际 Pilot 没有覆盖这些重要 P2 样本。

## 5. 初筛与分类复验

### 5.1 当前初筛数据

Pilot 发现记录：

- candidate：20
- uncertain：63
- excluded：1,101
- 候选主体：83

三档结果和理由已保存，这是进步。但绝大多数 `html_list` 项目没有摘要：`src/crawlers/html_list.py:115-117` 创建 `ListItem` 时未填 `summary`。因此实际流程通常仍是“标题筛选”，而不是“标题+摘要筛选”。

规则能让“战略性新兴产业+若干措施”等标题进入 uncertain，也能识别科技企业+融资组合；但如果标题宽泛、没有词典信号且列表无摘要，记录会在 `src/screener.py:108` 直接 excluded，正文永远不下载。164 个评测集 excluded 样本全部没有正文，当前无法通过人工标注验证这条路径的召回率。

### 5.2 评测集状态

- 总数 200：policy 36、excluded 164
- train 120、test 80
- 人工标签：0/200
- excluded 样本含正文：0/164
- URL 重复：0

因此，候选召回率、候选精确率、正式入库准确率和多标签质量全部属于**无法评估**，不能用 64 个代码测试代替分类效果指标。

### 5.3 LLM 校验仍存在的问题

1. 真实 LLM 未运行，当前 `classification_history` 227 条全部为 `rule_test` 且 `validated=0`。
2. `Classifier._validate()` 允许 `is_policy=true, relevance=A, primary_domain=null, domains=[]` 通过。隔离测试已复现；正式 A/B 政策可以没有主分类和领域关系。
3. Evidence 只用前 80 个去空白字符定位；超过 80 字的后半部分可不在正文中，仍可能保存整条 evidence。
4. 代码计算了 `cache_key`，但没有缓存表、文件或读取命中逻辑；重复分类仍会再次调用付费 API。整改报告所称“缓存幂等”没有实现。
5. `status=pending` 分支会清空既有 `primary_domain/relevance/summary` 并把正式政策改为 pending。对已正式收录政策执行无密钥重分类或在批次预算耗尽时，可能撤销有效结果。

## 6. 正文与附件复验

### 6.1 实际数据库结果

Pilot `raw_files` 共 93 条：

- 主 HTML：73 成功、7 失败
- 附件 PDF：3 成功、10 失败
- 93 条均有 SHA256，这是相较首次审计的重要改进

但“主页面成功”不能代表核心政策完整。典型证据：

- policy#32《医疗保障、气象服务领域“数据要素×”典型场景指引》主 HTML 只有 381 个字符，内容只是印发通知外壳并以“附件：……指引”结束；41 页核心 PDF 被标为扫描件、提取失败。该政策仍处于 `classification_pending`，真实 LLM 启用后会分析不完整外壳。
- policy#13 的核心 PDF 提取失败，但正文页面只包含导语和目录；同样进入分类队列。
- 6 条国务院记录只保存约 103 字官方摘要，`content_quality=0.3`，仍处于 `classification_pending`。
- 上海 API 候选 policy#54 有 7,009 字正文，但没有任何 `raw_files` 主文记录，无法以原始快照复核。

### 6.2 可复现代码缺陷

- `src/pipeline.py:279-280` 的成功条件只要求主文件成功；附件是否成功不参与最终完整性判断，`attach_fail` 计算后未使用。
- `src/extractor.py:401-404` 在正文过短但存在附件时直接把主文件 `extracted_ok=True`；若附件随后全部失败，管线仍可能把 3 个字符的“短通知”推进到 `fetched`。隔离测试已复现。
- `src/pipeline.py:295-308` 使用官方摘要时状态设为 `fetched`，而不是强制 `review_pending`。隔离测试证明 `content_quality=0.3` 的摘要可被 `_apply_classification` 直接改为正式 `included`。
- `src/pipeline.py:335-388` 的 NFRA/上海 API 路径以 `len(text)>100` 代替 `quality_pass()`，且不创建主文 `FileRecord`。隔离测试得到：900 字 API 文本被设为 `fetched`、`content_quality=0.0`、`raw_files=0`。
- `ExtractedDoc.unprocessed_attachments` 只存在于内存，没有数据库字段或日志落地，超过 5 个的附件并未留下逐 URL 审计记录。

## 7. SQLite 与数据质量复验

### 7.1 Pilot 数据库快照

| 指标 | 值 |
|---|---:|
| policies | 83 |
| discovered_items | 1,184 |
| raw_files | 93 |
| classification_history | 227 |
| included | 0 |
| classification_pending | 79 |
| review_pending | 2 |
| extract_failed_retryable | 1 |
| dead_letter | 1 |
| policy_domains / policy_tags | 0 / 0 |
| policy_departments | 3 条，覆盖 2 个政策 |
| policy_sources | 84，覆盖 83 个政策 |
| 空发布日期 | 0 |
| 空文号 | 30 |
| 空正文 | 3 |
| 外键错误 | 0 |

未发现同地区标准化标题重复、同地区文号重复或相同内容哈希重复；但是内容去重后的临时主体仍残留在 `policies` 表中：policy#61 被标为 `dead_letter`，`last_error` 表示已经合并到 policy#58，却未设置 `source_of_duplicate`，其原 `policy_sources` 仍保留。成功合并被伪装成死信，会污染失败统计和主体计数。

### 7.2 发文机关关系不可用

`_fetch_and_store()` 在 `src/pipeline.py:250-253` 重建条目时把 `issuer` 固定为空，随后 `parse_policy_metadata()` 也未传列表/API issuer。只有标题恰好符合联合发文正则的少数记录能生成机关：83 个候选中仅 3 个 `issuer_names` 非空、2 个政策有 `policy_departments` 关系。

这意味着“某部门发布的科技金融政策”目前无法可靠使用政策—发文机关关系查询，数据库未来扩展要求没有实际达成。

### 7.3 索引与约束

已有 published_at、region_id、title_norm、canonical_url、retry、classification_mode 索引；仍缺少原需求明确需要的 `first_seen_at`、`primary_domain`、`relevance` 及常用关联表反向查询索引。`processing_status` 仍没有 CHECK 约束。

## 8. 增量、重试和工程可靠性复验

### 8.1 分类失败不会重试（P1）

`src/pipeline.py:505-518` 把失败记录设为：

- `processing_status='classification_failed_retryable'`
- `classification_status='validation_failed'`

但 `_classify_queue()` 在 `src/pipeline.py:448-455` 只选择：

```sql
classification_status IN ('pending', NULL)
```

SQL 中 `NULL` 不能通过 `IN` 匹配，`validation_failed` 也不在集合内。隔离复现结果：失败政策到期后调用 `_classify_queue()`，状态不变、分类历史新增 0。所谓“分类失败可恢复”实际失效。

此外：

- 提取和分类共用 `attempt_count`，没有独立 `classification_attempts`；`fetch_attempts` 只在成功时加一。
- `_advance_failure_tx()` 的退避指数写成 `2 ** min(3, 0)`，永远是 1，不是指数退避。
- rule_test 的 79 个政策被反复处理，生成了 227 条无效历史。

### 8.2 人工审核 CLI 失效且底层不安全（P1）

- `src/cli.py:292-296` 只允许 `approve/reject`。
- `src/pipeline.py:595-596` 只接受 `approved/rejected`。
- 调用 CLI 合法参数会抛 `ValueError: decision must be approved/rejected`。

即使直接调用底层 `approved`，代码也不要求正文完整、相关性、主领域、领域关系或 evidence；人工按钮可把字段不完整的记录改为正式 included。

### 8.3 日志不能反映真实结果（P1/P2）

两次 Pilot 批次均记为 `done`，`crawl_logs.failed` 总和为 0；但当前存在 1 条提取失败重试和 1 条被误作 dead_letter 的合并记录。原因是 `_process_source()` 的统计只计列表筛选，后续 `_resume_pending()` 的提取/分类结果不回写来源日志，也不影响批次状态。

因此，长期无人值守时“批次 done”不能证明正文、附件或分类成功。

### 8.4 TLS 与安全

- 未发现硬编码 API 密钥或日志泄露凭据。
- 所有 HTTP 请求仍使用 `verify=False`，并全局禁用证书警告；这既降低传输真实性，也没有解决深圳 `BAD_ECPOINT`。
- 单站节流存在，但普通 HTTP 下载没有会话级重试；只有任务层延时重试，而且当前退避实现错误。

## 9. 实际执行记录

### 9.1 自动化测试

```text
python -B -m unittest discover -s tests -v
Ran 64 tests in 11.079s
OK
```

通过数量是真实可复现结果；测试期间出现一个未关闭 YAML 文件的 `ResourceWarning`，不影响断言结果。

### 9.2 数据库只读查询

- 对 `policies_v2.db`、`policies_pilot.db` 执行 `integrity_check`、`foreign_key_check`
- 查询政策/发现/分类/关系/原始文件/批次/来源状态
- 检查重复标题、文号、哈希、孤立关联、空字段、地区分布、来源分布
- 所有连接使用 SQLite `mode=ro`

### 9.3 隔离临时数据库复现

已复现：

1. 分类失败任务不被 `_classify_queue()` 重新选中；
2. CLI 的 `approve` 对底层审核函数触发 ValueError；
3. `content_quality=0.3` 的摘要记录可直接变为 included；
4. API 正文无质量门槛且不保存 raw_files；
5. 三字通知外壳+失败附件仍可变为 fetched；
6. 不同路径的同域链接被核验器算成 path_ratio=1.0。

临时目录退出后已自动清理，没有修改现有数据库。

### 9.4 低频在线抽查

- 抽查 18 条：11 条中央来源、7 条 Pilot 地方来源
- 17 条机械返回非空列表，深圳 1 条 TLS 失败
- 未做大规模抓取，仅请求每个列表的一页
- 发现证监会、科技部、人民银行、北京、上海的上述语义/导航/地区归属问题

## 10. 问题清单

### P0

本轮未发现仍在发生的 TEST MODE 正式入库、密钥泄露或数据库损坏。首次审计的 TEST MODE P0 已修复。

### P1（重大）

#### P1-1 分类失败重试队列失效

- 文件：`src/pipeline.py:448-455, 505-518`
- 证据：隔离数据库到期任务不产生新历史、状态不变。
- 影响：LLM 暂时错误、JSON 偶发不合格后会永久挂起。
- 修复：查询应覆盖 `classification_failed_retryable + validation_failed`；独立 `classification_attempts`；增加“失败→到期→成功”的真正队列测试。

#### P1-2 不完整正文和附件失败仍可正式分类

- 文件：`src/extractor.py:401-404`；`src/pipeline.py:279-308, 335-388`
- 证据：policy#32 的核心 41 页附件失败仍 pending；隔离测试中三字外壳变 fetched、摘要变 included。
- 影响：LLM 可能只分析通知外壳或摘要，生成错误领域、摘要和证据。
- 修复：增加 `content_completeness`/`attachment_required`/`needs_ocr` 状态；核心附件失败必须 `review_pending` 或 `extract_failed`，不得进入自动正式分类。

#### P1-3 地方 P2 和 45 地区实际覆盖严重不足

- 文件：`config/policy_sources.yaml`
- 证据：55 P1、2 P2，地方 P2=0；仅 7/45 地区启用且 verified；官方 AI 专项样本未出现在 Pilot 数据库。
- 影响：漏抓申报、专项资金、项目指南、场景征集和科技金融通知。
- 修复：先为中央和 6 个 Pilot 地区做覆盖差距表，每地只补少量高价值工信/科技/财政/金融 P2，不机械铺满部门。

#### P1-4 来源 verified 语义不可信

- 文件：`src/verify_sources.py:61-92, 101-190`；`data/source_verification.json`
- 证据：证监会新闻列表被标 verified；路径比例恒真缺陷；分页未验证。
- 影响：错误来源被当作长期政策入口，噪声和漏抓都无法及时发现。
- 修复：修正路径判定；强制详情 URL 模式/栏目归属；加入分页差异；verified 必须人工复核样本标题和机构对应。

#### P1-5 真实分类质量完全未验收

- 文件：`data/eval/dataset.jsonl`、`data/policies_pilot.db`
- 证据：0/200 标注、0 个正式 included、0 个领域/标签关系。
- 影响：无法判断 A/B、科技金融间接相关、多领域和 evidence 的真实准确性。
- 修复：先人工双人标注至少 80 条封存 test，再运行真实模型；报告微/宏多标签指标、候选召回率和误漏案例。

#### P1-6 发文机关关系基本不可用

- 文件：`src/pipeline.py:250-253, 275, 407-419`
- 证据：83 个候选仅 2 个有 policy_departments。
- 影响：联合发文和按部门查询不可信，去重层2也缺 issuer 依据。
- 修复：在 discovered/policies 保存列表 issuer；API 结构化 issuer 优先；无法映射时新增或进入规范化待审，而不是静默丢弃。

#### P1-7 人工审核命令失效且可绕过完整性约束

- 文件：`src/cli.py:292-296`；`src/pipeline.py:588-620`
- 证据：合法 CLI 参数与实现枚举不一致；底层 approve 不验证分类字段。
- 影响：不能完成无密钥人工闭环，也可能制造字段不完整的正式政策。
- 修复：统一枚举；批准时要求 A/B、主领域、至少一个领域、摘要、可定位 evidence、完整正文状态，并写审核历史。

#### P1-8 运行日志和批次成功状态失真

- 文件：`src/pipeline.py:50-84, 107-127, 637-647`
- 证据：任务存在失败，日志 failed=0、批次仍 done。
- 影响：无人值守监控会把部分失败误报为成功，无法告警。
- 修复：把 resume 的提取/分类结果汇总到 batch/source；定义 partial_failed；合并记录使用 duplicate_merged 而非 dead_letter。

### P2（一般）

1. **A/B 可缺主领域**：`src/classifier.py:86-105`；增加跨字段强约束。
2. **缓存未实现**：只有 cache_key，无命中读取；增加持久缓存及 prompt/model/text hash 唯一键。
3. **重试计数与退避错误**：提取/分类共用计数，指数恒为 0；拆分计数并按实际次数计算。
4. **重复合并残留假死信主体**：policy#61；引入 `duplicate_merged` 或事务性迁移关联并排除主体统计。
5. **发现状态陈旧**：82 条 discovery 仍 `fetch_pending`，对应政策已 `classification_pending`；每次状态推进同步发现状态。
6. **附件遗漏数未持久化**：为未处理附件建立记录或任务表。
7. **常用索引不足**：补 first_seen、relevance、primary_domain、关联表反向索引。
8. **上海区级过滤不完整**：按结构化 agency/行政代码过滤，不能只靠少量正则。
9. **所有 HTTP 禁用证书校验**：优先修复 CA/站点兼容，仅对明确站点做受控例外并记录。
10. **正文长度上限静默截断**：保存完整原始文件可以追溯，但应记录 `text_truncated`，避免 LLM 把截断文本当全文。

### P3（优化）

1. `docs/RUNBOOK.md` 的指定重分类示例仍使用旧语法，应改为 `--ids`。
2. 测试中存在未关闭文件的 ResourceWarning。
3. source verifier、pipeline 和配置备注存在“failed/verified”文字矛盾，应由单一状态源生成文档。

## 11. 建议修复顺序（可直接交给 ZCode）

1. 修复分类失败队列 SQL、独立重试次数和退避；增加真实“失败→到期→成功”测试。
2. 建立正文完整性门：附件承载核心内容时，附件失败/OCR 待办/仅摘要都不得自动 included。
3. 修复人工审核 CLI，并在批准路径强制完整分类字段与审核历史。
4. 修复来源核验器路径、分页和语义抽样；撤销证监会等错误 verified 状态。
5. 为中央+北京、上海、广东、浙江、江苏、深圳补最少量高价值 P2 来源，逐个给出真实列表/详情/附件证据。
6. 保存 API 主文原始响应与 SHA256；持久化遗漏附件和正文截断状态。
7. 保留列表/API issuer，完善部门实体和联合发文关系；目标是 Pilot 候选的发文机关覆盖率可量化且显著提高。
8. 修复批次统计，使提取、分类、死信和待复核进入同一批次结果；成功合并不得记 dead_letter。
9. 完成人工评测：先封存 test 标签，再接真实 LLM；不得边看模型输出边改答案。
10. 连续运行至少 7—14 天，证明新增发现、页面异常、重试、幂等、费用和告警稳定后再申请有限 Pilot。

## 12. 下一轮最低验收门槛

申请 `READY_FOR_LIMITED_PILOT` 前至少应满足：

1. 分类失败任务可自动重试并最终成功或进入明确死信；
2. 仅摘要、核心附件失败、扫描件未 OCR 的记录绝不自动正式入库；
3. 人工审核 CLI 真正可用且不能生成缺主领域/证据的正式记录；
4. 中央+6 个 Pilot 地区的 P1/P2 关键来源均有语义核验，不再把导航/新闻列表标 verified；
5. 深圳至少有一个可用替代官方入口；
6. Pilot 地方部门专项通知的已知样本可以被发现；
7. 至少 80 条封存测试集完成人工标注，并报告候选召回率、正式精确率和多标签指标；
8. 至少一批真实 LLM 结果具备可定位 evidence，且人工抽查通过；
9. 发文机关关系、原始快照、附件完整性和批次失败统计可追溯；
10. 连续增量运行无重复污染、永久挂起和静默失败。

## 13. 最终验收判定

**C. NEEDS_MAJOR_FIXES**

理由：核心发现与提取管线已经有真实运行证据，测试模式污染也已修复，因此不再是首次审计时的“完全不具备可信证据”的状态；但当前仍没有真实分类质量证据，且存在分类重试永久挂起、核心附件失败仍进入分类、来源 verified 误判、地方 P2 空白、人工审核失效和日志成功状态失真等重大缺陷。这些问题会直接影响长期监控的真实性、召回率和可恢复性，不能以“64 个测试通过”替代生产验收。
