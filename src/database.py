# -*- coding: utf-8 -*-
"""SQLite数据库：版本化迁移框架 + schema v2。

v2 关键变更（对应审计问题 P0-1 / P1-3 / P1-5 / P1-8 / P2-1 / P2-5 / P2-6）：
- policies 增加独立分类/审核状态、分类版本、重试计数与错误字段；
- processing_status 扩展为完整状态机（fetch/classify 队列可续跑）；
- 新增 classification_history（模型/提示词版本/原始输出/Token）；
- raw_files 记录真实类型/SHA256/大小/提取器/质量分/失败原因；
- sources 持久化 YAML 字符串 source_key，verification_status 可同步；
- crawl_batches 支持 done/partial_failed/failed；crawl_logs 支持 anomaly；
- discovered_items 增加处理阶段状态，成功入库必须回填 policy_id。

旧库 data/policies.db（v1）不修改；新运行使用 data/policies_v2.db。
"""
import sqlite3
import os
import re
import datetime
import logging

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 7

# 处理状态机（v2）。发现去重(discovered_items唯一键)与处理完成(状态机)彻底分离。
POLICY_STATUSES = (
    "fetch_pending",               # 已初筛为候选/待确认，等待抓正文
    "extract_failed_retryable",    # 正文提取失败，可重试
    "fetched",                     # 正文提取成功，等待分类
    "classification_pending",      # 进入分类队列（含TEST MODE无密钥时的驻留状态）
    "classification_failed_retryable",  # 分类失败，可重试（不重新下载正文）
    "review_pending",              # 待人工复核（分类存疑/去重冲突/超最大重试）
    "included",                    # 正式收录（仅真实LLM分类+证据校验通过，或人工批准）
    "excluded",                    # 排除（分类判定C/非政策）
    "dead_letter",                 # 超过最大重试次数的死信
    "archived_incomplete",         # 正文/摘要均不可得的静默归档（enrich_pipeline写入，
                                   # 只保留标题+链接，不进前端列表——对抗审查P2-8补登记）
    "duplicate_merged",            # 跨来源重复：已合并进既有主体（无独立处理流程）
)

# v1 全量结构（历史版本，用于把空库直接建到v1再迁移，保证迁移路径可测试）
V1_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS regions (
    region_id TEXT PRIMARY KEY, region_name TEXT NOT NULL,
    administrative_level TEXT NOT NULL, parent_region_id TEXT REFERENCES regions(region_id),
    administrative_code TEXT, monitored INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS departments (
    department_id INTEGER PRIMARY KEY AUTOINCREMENT, department_name TEXT NOT NULL,
    region_id TEXT REFERENCES regions(region_id), department_type TEXT, official_website TEXT,
    aliases TEXT, UNIQUE(department_name, region_id));
CREATE TABLE IF NOT EXISTS sources (
    source_id INTEGER PRIMARY KEY AUTOINCREMENT,
    department_id INTEGER REFERENCES departments(department_id),
    region_id TEXT NOT NULL REFERENCES regions(region_id),
    column_name TEXT NOT NULL, source_url TEXT NOT NULL,
    source_type TEXT NOT NULL CHECK(source_type IN ('P1','P2','P3')),
    domains_hint TEXT, collection_method TEXT NOT NULL,
    check_frequency TEXT DEFAULT 'daily', enabled INTEGER NOT NULL DEFAULT 1,
    verification_status TEXT NOT NULL DEFAULT 'unverified',
    last_checked_at TEXT, last_success_at TEXT, notes TEXT, UNIQUE(source_url));
CREATE TABLE IF NOT EXISTS policies (
    policy_id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
    document_number TEXT, document_number_norm TEXT,
    region_id TEXT NOT NULL REFERENCES regions(region_id),
    administrative_level TEXT NOT NULL, published_at TEXT,
    primary_domain TEXT, relevance TEXT, summary TEXT, full_text TEXT,
    canonical_url TEXT, content_hash TEXT, title_norm TEXT,
    classification_reason TEXT, classification_json TEXT,
    needs_review INTEGER DEFAULT 0, processing_status TEXT NOT NULL DEFAULT 'pending',
    source_of_duplicate INTEGER REFERENCES policies(policy_id),
    first_seen_at TEXT NOT NULL, last_checked_at TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS idx_policies_url ON policies(canonical_url)
    WHERE canonical_url IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_policies_published ON policies(published_at);
CREATE INDEX IF NOT EXISTS idx_policies_region ON policies(region_id);
CREATE INDEX IF NOT EXISTS idx_policies_title_norm ON policies(title_norm);
CREATE TABLE IF NOT EXISTS policy_domains (
    policy_id INTEGER NOT NULL REFERENCES policies(policy_id) ON DELETE CASCADE,
    domain_id TEXT NOT NULL, is_primary INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (policy_id, domain_id));
CREATE TABLE IF NOT EXISTS tags (tag_id INTEGER PRIMARY KEY AUTOINCREMENT,
    tag_name TEXT NOT NULL UNIQUE, tag_category TEXT DEFAULT 'tech');
CREATE TABLE IF NOT EXISTS policy_tags (
    policy_id INTEGER NOT NULL REFERENCES policies(policy_id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(tag_id) ON DELETE CASCADE,
    PRIMARY KEY (policy_id, tag_id));
CREATE TABLE IF NOT EXISTS policy_departments (
    policy_id INTEGER NOT NULL REFERENCES policies(policy_id) ON DELETE CASCADE,
    department_id INTEGER NOT NULL REFERENCES departments(department_id),
    is_lead INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (policy_id, department_id));
CREATE TABLE IF NOT EXISTS policy_regions (
    policy_id INTEGER NOT NULL REFERENCES policies(policy_id) ON DELETE CASCADE,
    region_id TEXT NOT NULL REFERENCES regions(region_id), PRIMARY KEY (policy_id, region_id));
CREATE TABLE IF NOT EXISTS policy_sources (
    policy_id INTEGER NOT NULL REFERENCES policies(policy_id) ON DELETE CASCADE,
    source_id INTEGER NOT NULL REFERENCES sources(source_id),
    discovered_url TEXT NOT NULL, discovered_at TEXT NOT NULL,
    is_canonical INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (policy_id, source_id, discovered_url));
CREATE TABLE IF NOT EXISTS crawl_batches (
    batch_id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, finished_at TEXT,
    trigger TEXT, status TEXT NOT NULL DEFAULT 'running', notes TEXT);
CREATE TABLE IF NOT EXISTS crawl_logs (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES crawl_batches(batch_id),
    source_id INTEGER REFERENCES sources(source_id), run_at TEXT NOT NULL,
    items_found INTEGER DEFAULT 0, items_new INTEGER DEFAULT 0, candidates INTEGER DEFAULT 0,
    included INTEGER DEFAULT 0, excluded INTEGER DEFAULT 0, failed INTEGER DEFAULT 0,
    failure_reason TEXT);
CREATE TABLE IF NOT EXISTS discovered_items (
    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES sources(source_id),
    batch_id INTEGER REFERENCES crawl_batches(batch_id),
    title TEXT, url TEXT NOT NULL, published_at TEXT,
    screen_result TEXT CHECK(screen_result IN ('candidate','uncertain','excluded','duplicate')),
    screen_reason TEXT, policy_id INTEGER REFERENCES policies(policy_id),
    discovered_at TEXT NOT NULL, UNIQUE(source_id, url));
CREATE TABLE IF NOT EXISTS raw_files (
    file_id INTEGER PRIMARY KEY AUTOINCREMENT,
    policy_id INTEGER REFERENCES policies(policy_id),
    url TEXT, file_type TEXT, file_path TEXT, sha256 TEXT,
    extracted_ok INTEGER, note TEXT, created_at TEXT NOT NULL);
"""

# v2 增量迁移（在v1基础上执行）
MIGRATION_2 = [
    "ALTER TABLE policies ADD COLUMN classification_mode TEXT "
    "CHECK(classification_mode IS NULL OR classification_mode IN ('rule_test','llm','human'))",
    "ALTER TABLE policies ADD COLUMN classification_status TEXT "
    "CHECK(classification_status IS NULL OR classification_status IN "
    "('pending','classified','validation_failed'))",
    "ALTER TABLE policies ADD COLUMN review_status TEXT "
    "CHECK(review_status IS NULL OR review_status IN ('pending','approved','rejected'))",
    "ALTER TABLE policies ADD COLUMN classification_version TEXT",
    "ALTER TABLE policies ADD COLUMN content_quality REAL",
    "ALTER TABLE policies ADD COLUMN issuer_names TEXT",
    "ALTER TABLE policies ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE policies ADD COLUMN fetch_attempts INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE policies ADD COLUMN last_attempt_at TEXT",
    "ALTER TABLE policies ADD COLUMN next_retry_at TEXT",
    "ALTER TABLE policies ADD COLUMN last_error TEXT",
    "ALTER TABLE policies ADD COLUMN official_summary TEXT",
    "ALTER TABLE discovered_items ADD COLUMN process_state TEXT "
    "CHECK(process_state IS NULL OR process_state IN "
    "('screened','linked','fetch_pending','processing','done'))",
    "ALTER TABLE sources ADD COLUMN source_key TEXT",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_sources_key ON sources(source_key) "
    "WHERE source_key IS NOT NULL",
    "ALTER TABLE sources ADD COLUMN anomaly_note TEXT",
    "ALTER TABLE crawl_logs ADD COLUMN anomaly TEXT",
    "CREATE TABLE IF NOT EXISTS classification_history ("
    "history_id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "policy_id INTEGER NOT NULL REFERENCES policies(policy_id) ON DELETE CASCADE, "
    "classification_mode TEXT NOT NULL, model TEXT, prompt_version TEXT, "
    "rule_version TEXT, executed_at TEXT NOT NULL, raw_output TEXT, "
    "validated INTEGER NOT NULL DEFAULT 0, error TEXT, prompt_tokens INTEGER, "
    "completion_tokens INTEGER, cache_key TEXT)",
    "ALTER TABLE raw_files ADD COLUMN file_role TEXT DEFAULT 'main'",
    "ALTER TABLE raw_files ADD COLUMN real_type TEXT",
    "ALTER TABLE raw_files ADD COLUMN file_size INTEGER",
    "ALTER TABLE raw_files ADD COLUMN extractor TEXT",
    "ALTER TABLE raw_files ADD COLUMN quality_score REAL",
    "ALTER TABLE raw_files ADD COLUMN fail_reason TEXT",
    "ALTER TABLE raw_files ADD COLUMN attach_index INTEGER",
    "CREATE INDEX IF NOT EXISTS idx_policies_next_retry ON policies(next_retry_at) "
    "WHERE next_retry_at IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_policies_mode ON policies(classification_mode)",
]


# ---- v3 增量迁移（第四轮）----
MIGRATION_3 = [
    "ALTER TABLE policies ADD COLUMN classification_attempts INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE policies ADD COLUMN content_completeness TEXT "
    "CHECK(content_completeness IS NULL OR content_completeness IN "
    "('complete','partial','summary_only','attachment_failed','needs_ocr','text_truncated','incomplete','unknown'))",
    "ALTER TABLE policies ADD COLUMN unprocessed_attachments TEXT",
    "ALTER TABLE policies ADD COLUMN official_summary TEXT",
    "ALTER TABLE discovered_items ADD COLUMN issuer TEXT",
    "CREATE INDEX IF NOT EXISTS idx_policies_first_seen ON policies(first_seen_at)",
    "CREATE INDEX IF NOT EXISTS idx_policies_primary_domain ON policies(primary_domain)",
    "CREATE INDEX IF NOT EXISTS idx_policies_relevance ON policies(relevance)",
    "CREATE INDEX IF NOT EXISTS idx_pd_domain ON policy_domains(domain_id)",
    "CREATE INDEX IF NOT EXISTS idx_pt_tag ON policy_tags(tag_id)",
    "CREATE INDEX IF NOT EXISTS idx_pdep_dep ON policy_departments(department_id)",
    "CREATE TABLE IF NOT EXISTS llm_cache (cache_key TEXT PRIMARY KEY, mode TEXT, "
    "result_json TEXT, created_at TEXT)",
    # 第十轮一/二：元数据冲突与批次补全统计
]

# ---- v4 增量迁移（第十一轮三）----
MIGRATION_4 = [
    "CREATE TABLE IF NOT EXISTS metadata_conflicts ("
    "conflict_id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "source_id INTEGER NOT NULL, discovered_item_id INTEGER NOT NULL, "
    "url TEXT NOT NULL, field_name TEXT NOT NULL, "
    "old_value TEXT, new_value TEXT, batch_id INTEGER, detected_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_mc_item ON metadata_conflicts(discovered_item_id)",
    "CREATE TABLE IF NOT EXISTS batch_metrics ("
    "batch_id INTEGER PRIMARY KEY, published_at_filled INTEGER DEFAULT 0, "
    "issuer_filled INTEGER DEFAULT 0, title_filled INTEGER DEFAULT 0, "
    "conflict_count INTEGER DEFAULT 0, metadata_refresh_attempted INTEGER DEFAULT 0, "
    "metadata_refresh_succeeded INTEGER DEFAULT 0, metadata_refresh_failed INTEGER DEFAULT 0)",
    "ALTER TABLE discovered_items ADD COLUMN last_seen_batch_id INTEGER",
    "ALTER TABLE discovered_items ADD COLUMN last_seen_at TEXT",
    "ALTER TABLE discovered_items ADD COLUMN seen_count INTEGER NOT NULL DEFAULT 1",
    "CREATE INDEX IF NOT EXISTS idx_di_last_seen ON discovered_items(last_seen_at)",
]

# 空库直接建v2的完整结构（等价于 V1_SCHEMA + MIGRATION_2 结果）
V2_SCHEMA = V1_SCHEMA + "\n" + "\n".join(s.strip().rstrip(";") + ";" for s in [
    """CREATE TABLE IF NOT EXISTS classification_history (
        history_id INTEGER PRIMARY KEY AUTOINCREMENT,
        policy_id INTEGER NOT NULL REFERENCES policies(policy_id) ON DELETE CASCADE,
        classification_mode TEXT NOT NULL,
        model TEXT, prompt_version TEXT, rule_version TEXT,
        executed_at TEXT NOT NULL,
        raw_output TEXT, validated INTEGER NOT NULL DEFAULT 0,
        error TEXT, prompt_tokens INTEGER, completion_tokens INTEGER,
        cache_key TEXT)""",
])

# ---- v5 增量迁移（LLM政策信息富化轮）----
# 发文单位证据（policies.issuer_extraction JSON + policy_departments来源/置信度/证据）
# 与富化运行计量（classification_history 费用/调用状态 + enrich_runs 批次表）。
MIGRATION_5 = [
    "ALTER TABLE policies ADD COLUMN issuer_extraction TEXT",
    "ALTER TABLE policies ADD COLUMN enrichment_version TEXT",
    "ALTER TABLE classification_history ADD COLUMN cost_estimated REAL",
    "ALTER TABLE classification_history ADD COLUMN call_status TEXT",
    "ALTER TABLE classification_history ADD COLUMN finish_reason TEXT",
    "ALTER TABLE policy_departments ADD COLUMN extraction_source TEXT "
    "CHECK(extraction_source IS NULL OR extraction_source IN "
    "('deterministic','official_api','html_metadata','llm','manual'))",
    "ALTER TABLE policy_departments ADD COLUMN extraction_confidence REAL",
    "ALTER TABLE policy_departments ADD COLUMN supporting_text TEXT",
    "CREATE INDEX IF NOT EXISTS idx_policies_enrich_v ON policies(enrichment_version)",
    "CREATE TABLE IF NOT EXISTS enrich_runs ("
    "run_id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, "
    "finished_at TEXT, trigger TEXT, model TEXT, classification_version TEXT, "
    "items_attempted INTEGER DEFAULT 0, items_succeeded INTEGER DEFAULT 0, "
    "items_failed INTEGER DEFAULT 0, items_skipped INTEGER DEFAULT 0, "
    "items_cached INTEGER DEFAULT 0, llm_calls INTEGER DEFAULT 0, "
    "prompt_tokens INTEGER DEFAULT 0, completion_tokens INTEGER DEFAULT 0, "
    "cost_total REAL, unknown_token_events INTEGER DEFAULT 0, "
    "currency TEXT, limit_reached TEXT, error TEXT)",
]

# v6（残留缺口R1/去重长期方案）：document_number 等值索引——
# 层2文号去重的快路径前提（库增大后 LIMIT 400 窗口扫描改为索引等值命中）。
MIGRATION_6 = [
    "CREATE INDEX IF NOT EXISTS idx_policies_docnum ON policies(document_number)",
    "CREATE INDEX IF NOT EXISTS idx_policies_region ON policies(region_id, processing_status)",
]

# v7（第三轮#2）：document_number_norm 影子列——normalize_doc_number的
# SQL可表达子集，由触发器自动维护，层2归一化判重走该列等值索引，
# 彻底消除兜底窗口扫描的LIMIT 400截断。
# SQL归一化=去全部空白+全角括号→[]+小写（全角数字变体在实际文号中罕见，
# 由Python侧精确复核兜底，宁可多召回不会漏）。


def _docnum_norm_sql(col: str) -> str:
    """程序化构造replace链（手工数括号易错，见构建失败史）。"""
    expr = f"COALESCE({col},'')"
    for f, t in [(" ", ""), ("\u3000", ""), ("\t", ""), ("\n", ""), ("\r", ""),
                 ("\u3014", "["), ("\u3010", "["), ("\uff08", "("), ("\uff5b", "{"),
                 ("\u3015", "]"), ("\u3011", "]"), ("\uff09", ")"), ("\uff5d", "}")]:
        expr = f"replace({expr},'{f}','{t}')"
    return "lower(" + expr + ")"


MIGRATION_7 = [
    "ALTER TABLE policies ADD COLUMN document_number_norm TEXT",
    "CREATE INDEX IF NOT EXISTS idx_policies_docnum_norm "
    "ON policies(document_number_norm) WHERE document_number_norm IS NOT NULL "
    "AND document_number_norm != ''",
    "CREATE TRIGGER IF NOT EXISTS trg_policies_docnum_norm_ins "
    "AFTER INSERT ON policies BEGIN "
    "UPDATE policies SET document_number_norm = " +
    _docnum_norm_sql("NEW.document_number") +
    " WHERE NEW.rowid = policies.rowid; END",
    "CREATE TRIGGER IF NOT EXISTS trg_policies_docnum_norm_upd "
    "AFTER UPDATE OF document_number ON policies BEGIN "
    "UPDATE policies SET document_number_norm = " +
    _docnum_norm_sql("NEW.document_number") +
    " WHERE NEW.rowid = policies.rowid; END",
]

MIGRATIONS = {1: [], 2: MIGRATION_2, 3: MIGRATION_3, 4: MIGRATION_4, 5: MIGRATION_5,
              6: MIGRATION_6, 7: MIGRATION_7}


def get_db(db_path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(str(db_path)) or ".", exist_ok=True)
    conn = sqlite3.connect(str(db_path), isolation_level=None)  # 显式事务控制
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> set:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _idempotent_migrate(conn: sqlite3.Connection, stmt: str):
    """幂等执行单条迁移：ALTER ADD COLUMN列已存在跳过；CREATE TABLE IF NOT EXISTS
    在表已存在但缺关键列时跳过（残缺表保留待人工修复，不中断迁移）。"""
    m = re.match(r"ALTER TABLE (\w+) ADD COLUMN (\w+)", stmt, re.I)
    if m:
        table, col = m.group(1), m.group(2)
        if col in _columns(conn, table):
            return False
    m2 = re.match(r"CREATE TABLE IF NOT EXISTS (\w+)", stmt, re.I)
    if m2:
        table = m2.group(1)
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,)).fetchone()
        if exists:
            return False
    m3 = re.match(r"CREATE (?:UNIQUE )?INDEX IF NOT EXISTS \w+ ON (\w+)\(([^)]+)\)", stmt, re.I)
    if m3:
        table, cols = m3.group(1), [c.strip().split()[0] for c in m3.group(2).split(",")]
        have = _columns(conn, table)
        if not have or any(c not in have for c in cols if not c.startswith('"')):
            return False   # 表不存在或列残缺：跳过索引
    try:
        conn.execute(stmt)
        return True
    except sqlite3.OperationalError as e:
        if "duplicate column" in str(e).lower():
            return False
        raise


def init_db(db_path: str) -> sqlite3.Connection:
    """初始化/迁移数据库到最新版本（第四轮一：幂等+字段真实存在检查）。

    - 不只依赖schema_migrations版本号：每条迁移逐项检查字段是否已存在；
    - 已含部分v3字段的库可重复执行不报错；
    - 缺v3字段的旧v2库自动补齐。
    """
    import re as _re
    conn = get_db(db_path)
    conn.executescript(V1_SCHEMA)  # v1基线（已存在的表不重建）
    cur = conn.execute("SELECT MAX(version) v FROM schema_migrations")
    current = cur.fetchone()["v"] or 0
    if current < 1:
        conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES(1, ?)",
                     (now_iso(),))
        current = 1
    applied_any = False
    for version in range(2, SCHEMA_VERSION + 1):
        stmts = MIGRATIONS.get(version, [])
        for stmt in stmts:
            applied_any |= _idempotent_migrate(conn, stmt)
        if current < version:
            conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES(?, ?)",
                         (version, now_iso()))
            logger.info("数据库已迁移至版本 %s (%s)", version, db_path)
        elif applied_any:
            # 字段已补齐但版本记录落后：同步版本号（6.7一致性）
            exists = conn.execute("SELECT 1 FROM schema_migrations WHERE version=?",
                                  (version,)).fetchone()
            if not exists:
                conn.execute("UPDATE schema_migrations SET version=?, applied_at=? "
                             "WHERE version < ?", (version, now_iso(), version))
            logger.info("数据库版本%s字段补齐并同步版本记录 (%s)", version, db_path)
    # v7存量回填：触发器只覆盖新写入，旧行的document_number_norm在此补齐
    # （幂等：只更新影子列为空但有文号的行）
    try:
        cols = _columns(conn, "policies")
        if "document_number_norm" in cols:
            n = conn.execute(
                "SELECT COUNT(*) FROM policies WHERE document_number_norm IS NULL "
                "AND document_number IS NOT NULL AND document_number != ''"
            ).fetchone()[0]
            if n:
                from src.settings import normalize_doc_number
                rows = conn.execute(
                    "SELECT rowid, document_number FROM policies "
                    "WHERE document_number_norm IS NULL "
                    "AND document_number IS NOT NULL AND document_number != ''"
                ).fetchall()
                conn.executemany(
                    "UPDATE policies SET document_number_norm=? WHERE rowid=?",
                    [(normalize_doc_number(r[1]) or None, r[0]) for r in rows])
                conn.commit()
                logger.info("document_number_norm 存量回填 %s 行 (%s)", n, db_path)
    except Exception:
        logger.exception("document_number_norm 回填失败（不阻塞迁移）")
    conn.commit()
    return conn


def now_iso() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def now_iso_plus_seconds(seconds: int) -> str:
    return (datetime.datetime.now() + datetime.timedelta(seconds=seconds)).strftime(
        "%Y-%m-%d %H:%M:%S")
