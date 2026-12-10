# 中国AI产业政策监控系统 — 运行说明

## 1. 环境与依赖

- Python 3.10+
- 依赖清单见 `requirements.txt`：

```bash
pip install -r requirements.txt
```

核心依赖：requests, beautifulsoup4, lxml, PyYAML, openai（LLM分类）, python-docx（Word解析）, PyMuPDF（PDF解析, 已随fitz安装）。

## 2. LLM API密钥配置（重要）

系统通过环境变量读取LLM配置，**不硬编码密钥**：

```bash
# Windows (Git Bash)
export LLM_BASE_URL="https://api.openai.com/v1"   # 任意OpenAI兼容接口
export LLM_API_KEY="sk-..."
export LLM_MODEL="gpt-4o-mini"
```

- 未配置 `LLM_API_KEY` 时系统自动进入 **TEST MODE**：
  采集、初筛、正文提取、去重、入库全部正常执行；
  分类环节使用基于词典的保守参考结果，`needs_review=1`，
  摘要带 `[TEST MODE 未调用LLM]` 前缀，**不产生正式分类**。
- 配置密钥后，运行 `python -m src.cli reclassify --pending` 即可批量补充分类。

## 2.5 .env 与真实LLM（第四轮）

- 项目根目录 `.env`（已列入.gitignore）提供 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL
  及计价参数（LLM_INPUT_PRICE_PER_1M / LLM_OUTPUT_PRICE_PER_1M / LLM_MAX_BATCH_COST /
  LLM_MAX_ITEMS_PER_RUN / LLM_MAX_OUTPUT_TOKENS）；
- OS环境变量优先于.env；无密钥自动进入rule_test模式（不产生正式included）；
- **权威数据库：data/policies_v3.db（schema v3）**；LLM试验库
  data/policies_llm_pilot.db；历史库（policies.db/policies_v2.db/policies_pilot.db）只读保留。

## 3. 数据库初始化

首次运行任何命令时自动初始化 `data/policies.db`（SQLite，含12张表和索引），
并从 `config/regions.yaml`、`config/policy_sources.yaml` 同步主数据。
无需手工建库。

## 4. 手动执行采集

```bash
# 全量（所有启用来源）
python -m src.cli run

# 指定来源（数据库source_id）
python -m src.cli run --sources 1,3,11

# 只扫描+初筛（不下载正文，快速）
python -m src.cli run --no-fetch

# 跳过LLM分类（只入库原文）
python -m src.cli run --no-classify

# 每来源扫描页数（默认3页，首栏足够日常增量）
python -m src.cli run --max-pages 2
```

运行日志写入 `logs/pipeline.log`，批次统计同时打印到终端。

## 5. 定时运行

两种方式（任选其一）：

1. **系统计划任务 / crontab**（推荐，更稳定）：

```bash
# crontab示例：每天 08:00
0 8 * * * cd /path/to/政策文件抓取 && python -m src.cli run >> logs/cron.log 2>&1
```

2. **内置调度进程**（需 `pip install schedule`）：

```bash
python -m src.cli schedule    # 每天08:00自动运行，前台阻塞
```

重复运行不会产生重复数据（`discovered_items(source_id,url)` 唯一约束幂等）。

## 6. 查看数据库内容

```bash
python -m src.cli stats                     # 总体统计
python -m src.cli query --region BJ         # 北京政策
python -m src.cli query --domain 02         # 算力领域
python -m src.cli query --relevance A       # 直接相关
python -m src.cli query --days 7            # 近7天新增
python -m src.cli query --status included --urls
python -m src.cli show 43                   # 单条政策完整信息
python -m src.cli sources                   # 来源清单与核验状态
```

也可直接SQL查询（未来网站/飞书推送的查询基础）：

```sql
-- 某领域政策（含多领域关联）
SELECT p.title, r.region_name, p.published_at, p.summary, p.canonical_url
FROM policies p JOIN policy_domains pd USING(policy_id)
JOIN regions r USING(region_id)
WHERE pd.domain_id='02' AND p.relevance='A'
ORDER BY p.published_at DESC;

-- 某标签下政策
SELECT p.title FROM policies p
JOIN policy_tags pt USING(policy_id) JOIN tags t USING(tag_id)
WHERE t.tag_name='算力券';

-- 同时涉及算力和科技金融的政策
SELECT p.title FROM policies p
JOIN policy_domains a ON p.policy_id=a.policy_id AND a.domain_id='02'
JOIN policy_domains b ON p.policy_id=b.policy_id AND b.domain_id='03';
```

## 7. 重新处理分类错误的政策

```bash
python -m src.cli reclassify 43 56        # 指定policy_id重分类
python -m src.cli reclassify --pending    # 重跑全部error和needs_review条目
```

## 8. 新增监控来源

编辑 `config/policy_sources.yaml`，追加一条：

```yaml
- source_id: XX-ZFWJ            # 唯一标识
  region_id: XX                 # 必须是regions.yaml中的region_id
  department_name: 某某人民政府    # 发文机构（自动建departments记录）
  column_name: 某某-政策文件
  source_url: https://...       # 栏目列表页
  source_type: P1               # P1正式政策/P2专项通知/P3新闻
  domains_hint: "01,02"
  collection_method: html_list  # gov_api/miit_api/nfra_api/shanghai_api/jpage_dataproxy/html_list
  check_frequency: daily
  verification_status: unverified
  extra:                        # html_list可选：精确选择器
    item_selector: ".viewList"
```

然后核验并启用：

```bash
python -m src.cli verify --region XX    # 核验通过会写入data/source_verification.json
# 核验OK后把 yaml 中 enabled 置 true（默认true）、verification_status 改 verified
python -m src.cli run --sources <新source_id>
```

新增来源**不需要修改任何核心代码**（除非遇到新的页面类型需注册采集器）。

## 9. 更新政策领域词典

编辑 `config/policy_rules.yaml`：
- `strong_triggers`：按领域增删强触发词；
- `combo_triggers`：组合规则（any_of × with_any_of 同句共现）；
- `weak_triggers` / `weak_upgrade_contexts`：弱关联词及其升级条件；
- `title_exclusions`：标题排除词；
- `llm_system_prompt`：LLM分类提示词。

修改保存即生效，重启无需编译。初筛规则回归测试：

```bash
python -m tests.test_screener
```

## 10. 目录结构

```
config/    regions.yaml(45地区) policy_sources.yaml(56来源) policy_rules.yaml(五领域词典)
src/       settings/database/screener/extractor/classifier/pipeline/verify_sources/cli
           crawlers/(gov_api miit_api nfra_api shanghai_api jpage html_list)
data/      policies.db(SQlite) raw/(原始快照) source_verification.json
docs/      本说明 + 来源审计 + 验证报告 + 分类规则
logs/      pipeline.log
tests/     test_screener.py (22个用例)
```
