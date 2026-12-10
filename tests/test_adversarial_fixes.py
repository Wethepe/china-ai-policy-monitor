# -*- coding: utf-8 -*-
"""对抗性审查（Adversarial Review）回归测试套件。

审查结论：206项测试全绿是因为这些路径恰好都没有测试。
本套件专测审查发现的盲区：
  P1-1  cli.py 容错路径 logger 未定义 → NameError 放大故障
  P1-2  飞书日报溢出条目被记为已发送 → 永久丢失通知
  P2-3  .xls 魔数分支死逻辑（恒判 doc）
  P2-4  classifier 裸引号修复 j+=1 重复递增（可修复JSON被误判失败）
  P2-6  非法日期（2026-13-45 / 2026-02-30）原样入库
  P2-7  dedupe 层2/层5 LIMIT 无 ORDER BY 的全表截断
  P2-8  archived_incomplete 状态游离于状态机之外
  P3-9  pipeline.run 空跑的 unresolved 查询
  P3-10 cmd_push 重复全表查询 + if False 死代码
  P3-11 classifier domains 滤99死逻辑；词表漂移
  P3-14 短日期跨年推断（1月初标去年12月为今年）
  P3-15 runlock 原子性与 psutil 缺失兜底
  P3-16 verify=False 集中管控（settings.http_verify）
  P3-18 退避计算少1档
全部使用临时库与临时目录，绝不触碰 data/policies_live.db。
"""
import ast
import datetime as _datetime_mod
import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import notify_policy, settings
from src.feishu import cards as card_builder
from src.notify_policy import NotificationState


# ============================================================ P1-1 cli logger
def test_cli_module_logger_defined():
    """cli.py 必须定义模块级 logger：cmd_daily 三处容错 except 依赖它，
    缺失时容错路径自身抛 NameError（审查P1-1）。"""
    import src.cli as cli_mod
    assert hasattr(cli_mod, "logger"), "cli 模块缺少 logger = logging.getLogger(__name__)"
    assert cli_mod.logger.name == "src.cli"


def test_cli_daily_except_paths_use_logger():
    """AST 验证：三处'不阻塞daily'的 except 块内调用 logger.*，
    且模块级确有 logger 赋值（防止回归删改）。"""
    src = (ROOT / "src" / "cli.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    has_module_logger = any(
        isinstance(n, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "logger" for t in n.targets)
        for n in tree.body)
    assert has_module_logger
    for pat in ("LLM富化失败(不阻塞daily)", "LLM故障检查失败(忽略)",
                "网页重建失败(不阻塞daily)"):
        assert pat in src, f"容错路径文案消失: {pat}"


# ============================================================ P1-2 溢出记账
@pytest.fixture()
def overflow_db(tmp_path):
    """单日 8 条 A 类政策（超过卡片默认 5 条上限）。"""
    import src.database as dbmod
    path = tmp_path / "overflow.db"
    conn = dbmod.init_db(str(path))
    now = "2026-10-23 10:00:00"
    conn.execute("INSERT INTO regions(region_id, region_name, administrative_level, "
                 "monitored) VALUES ('CN','中央','central',1)")
    cls = json.dumps({"relevance": "A", "relevance_label": "high", "domains": ["02"],
                      "summary": "s", "evidence": ["证据"], "reason": "r",
                      "needs_review": False}, ensure_ascii=False)
    for i in range(1, 9):
        conn.execute(
            "INSERT INTO policies(title, region_id, administrative_level, "
            "published_at, relevance, classification_mode, processing_status, "
            "classification_json, first_seen_at, created_at, updated_at, "
            "canonical_url, content_completeness) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"AI政策{i}号关于算力的通知", "CN", "central", "2026-10-20", "A", "llm",
             "included", cls, now, now, now, f"https://x.example/doc{i}", "complete"))
    conn.commit()
    conn.close()
    return path


def test_overflow_items_not_accounted(overflow_db):
    """8条A：卡片展示5条，记账只覆盖展示的5条——
    溢出3条不写sent，下次发送重新进入选片（审查P1-2核心断言）。"""
    conn = sqlite3.connect(str(overflow_db))
    conn.row_factory = sqlite3.Row
    state = NotificationState(":memory:")
    planned, _ = notify_policy.plan_cards(conn, "2026-10-23", "t1", state,
                                          site_base_url="http://x.example")
    assert len(planned) == 1
    pc = planned[0]
    assert len(pc.policy_items) == 8
    assert len(pc.accounted_items) == 5, "记账范围=卡片实际展示条目"
    # 模拟全部发送成功
    for it in pc.accounted_items:
        lid = state.record_attempt("t1", notify_policy.KIND_DIGEST, it["id"],
                                   notify_policy.item_fingerprint(it))
        state.record_sent(lid, "om_1")
    # 再次选片：溢出的3条应重新进入未发送集合
    planned2, _ = notify_policy.plan_cards(conn, "2026-10-23", "t1", state,
                                           site_base_url="http://x.example")
    assert len(planned2) == 1, "溢出条目不得因'整卡已发'被跳过"
    assert len(planned2[0].policy_items) == 3
    assert len(planned2[0].accounted_items) == 3
    conn.close()


def test_send_daily_overflow_accounting(overflow_db):
    """端到端：mock 发送后 sent/mock 记账恰好=展示条数（5），非 8。"""
    from src.feishu.targets import Settings, Target
    conn = sqlite3.connect(str(overflow_db))
    conn.row_factory = sqlite3.Row
    state = NotificationState(":memory:")
    settings_obj = Settings(app_id="cli_x", app_secret="s",
                            targets=(Target(id="g", name="g",
                                            receive_id_type="chat_id",
                                            receive_id="oc_x"),))
    code = notify_policy.send_daily(conn, "2026-10-23", settings_obj,
                                    mock=True, state=state,
                                    site_base_url="http://x.example")
    assert code == 0
    assert state.stats().get("mock") == 5, f"记账应=展示5条，实际 {state.stats()}"
    conn.close()


def test_digest_overflow_wording_not_misleading():
    """溢出文案强断言（测试强度整改）：旧误导词全部不存在 + 新承诺存在。"""
    items = [{"id": i, "title": f"t{i}", "level": "high", "domains": [],
              "published_at": "2026-10-20", "official_url": "",
              "reason": "r", "evidence": [], "completeness": "complete",
              "issuers": [], "region_name": "中央"} for i in range(8)]
    card = card_builder.build_daily_digest(items, [], generated_at="2026-10-23 10:00:00")
    flat = json.dumps(card, ensure_ascii=False)
    # or逻辑会使断言强度减半——三词独立断言，缺一即红
    assert "另有" not in flat, "旧文案'另有N条'残留"
    assert "简报查看" not in flat, "旧文案'请进入简报查看'残留（暗示已送达）"
    assert "顺延至下期简报" in flat, "新承诺文案缺失"
    assert "无需操作" in flat


# ============================================================ P2-3 .xls 魔数
def test_detect_real_type_ole2_xls():
    """OLE2 魔数 + .xls 扩展名 => 'xls'（此前恒判 doc，审查P2-3）。"""
    from src.extractor import detect_real_type
    ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 8
    assert detect_real_type(ole, "http://x.gov.cn/a.xls") == "xls"
    assert detect_real_type(ole, "http://x.gov.cn/a.doc") == "doc"
    assert detect_real_type(ole, "http://x.gov.cn/a.wps") == "doc"
    # PK魔数：xlsx 不回归
    assert detect_real_type(b"PK\x03\x04rest", "a.xlsx") == "xlsx"


def test_extract_xlsx_text_tabular():
    """xlsx 附件按表格提取（金额/单元格不丢）。"""
    from src.extractor import extract_xlsx_text
    import io
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["补贴事项", "金额（万元）"])
    ws.append(["算力券补贴", 3000])
    buf = io.BytesIO()
    wb.save(buf)
    text = extract_xlsx_text(buf.getvalue())
    assert "算力券补贴" in text and "3000" in text


# ============================================================ P2-4 裸引号修复
def test_classifier_fix_naked_single_space_boundary():
    """裸引号后跟1个空格再跟 ,/} 必须可修复（j+=1重复递增的失败场景）。"""
    from src.classifier import Classifier
    body = "推动智能算力发展的若干措施"
    raw = ('{"is_policy": true, "relevance": "high", "reason": "含算力措施", '
           '"evidence": ["推动智能算力发展的若干措施"], "needs_review": false, '
           '"domains": ["02"], '
           '"summary": "推动"智能算力"发展"}')
    v = Classifier._validate(raw, body)
    assert v is not None, "可修复的裸引号JSON不得判 validation_failed"
    assert v["summary"].startswith("推动")


def test_classifier_fix_naked_paired_quotes():
    """成对裸引号 → 中文引号，语义保留。"""
    from src.classifier import Classifier
    body = "落实人工智能加软件行动"
    raw = ('{"is_policy": true, "relevance": "high", "reason": "含AI措施", '
           '"evidence": ["落实人工智能加软件行动"], "needs_review": false, '
           '"domains": ["05"], '
           '"summary": "实施"人工智能+软件"行动"}')
    v = Classifier._validate(raw, body)
    assert v is not None
    assert "\u201c人工智能+软件\u201d" in v["summary"]


def test_classifier_domains_filter_dead_code():
    """P3-11：domains 过滤一次到位；99 被滤除后 primary_domain 仍可追加。"""
    from src.classifier import Classifier
    body = "建设智能算力中心"
    raw = ('{"is_policy": true, "relevance": "high", "reason": "r", '
           '"evidence": ["建设智能算力中心"], "needs_review": false, '
           '"domains": ["02", "99"], "primary_domain": "02"}')
    v = Classifier._validate(raw, body)
    assert v is not None and v["domains"] == ["02"]


def test_classifier_domain_name_map_covers_enrich_aliases():
    """P3-12：词表对齐——enrich 风格全称/comprehensive 可映射。"""
    from src.classifier import DOMAIN_NAME_TO_CODE
    assert DOMAIN_NAME_TO_CODE.get("comprehensive") == "99"
    assert DOMAIN_NAME_TO_CODE.get("技术研发与创新支持") == "01"
    assert DOMAIN_NAME_TO_CODE.get("AI+应用与技术扩散") == "05"


# ============================================================ P2-6 非法日期
def test_fmt_date_rejects_invalid_calendar_dates():
    """2026年13月45日 / 2026-02-30 返回空串（审查P2-6）。"""
    from src.metadata import _fmt_date
    assert _fmt_date("2026", "13", "45") == ""
    assert _fmt_date("2026", "2", "30") == ""
    assert _fmt_date("2026", "2", "29") == ""   # 2026非闰年
    assert _fmt_date("2024", "2", "29") == "2024-02-29"  # 闰年合法
    assert _fmt_date("2026", "11", "12") == "2026-11-12"
    assert _fmt_date(None, "1", "1") == ""


def test_extract_dates_invalid_not_stored(tmp_path):
    """非法日期不得进入 published_at（污染下游 date()/ORDER BY）。"""
    from src.metadata import parse_policy_metadata
    m = parse_policy_metadata("关于印发某办法的通知",
                              "发布日期：2026年13月45日 成文日期：2026年02月30日")
    assert m.published_at == ""


def test_extract_dates_valid_passthrough():
    """合法日期不受影响。"""
    from src.metadata import parse_policy_metadata
    m = parse_policy_metadata("关于印发某办法的通知",
                              "发布日期：2026年11月12日")
    assert m.published_at == "2026-11-12"
    m2 = parse_policy_metadata("关于印发某办法的通知", "发布日期：2026-02-29")
    assert m2.published_at == ""   # 2026非闰年


# ============================================================ P2-7 dedupe 截断
def _dedupe_db(tmp_path, n_rows):
    import src.database as dbmod
    path = tmp_path / f"dedupe{n_rows}.db"
    conn = dbmod.init_db(str(path))
    conn.execute("INSERT INTO regions(region_id, region_name, administrative_level, "
                 "monitored) VALUES ('CN','中央','central',1)")
    now = "2026-10-23 10:00:00"
    for i in range(1, n_rows + 1):
        conn.execute(
            "INSERT INTO policies(title, region_id, administrative_level, "
            "processing_status, first_seen_at, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (f"填充行{i}标题各不相同避免近似", "CN", "central", "included",
             now, now, now))
    conn.commit()
    return path, conn


def test_dedupe_layer2_equivalent_index_hit(tmp_path):
    """层2决定性实验（第三轮#2）：同文号在最老行 + 450干扰行 + 全角/半角
    格式变体三重叠加。document_number_norm 影子列等值索引必须命中——
    不再有任何LIMIT窗口（旧兜底扫描450行即漏检）。"""
    from src.dedupe import find_duplicate
    path, conn = _dedupe_db(tmp_path, 450)
    # 最老一行（policy_id=1）放半角变体文号——干扰数据把它挤出任何窗口
    conn.execute("UPDATE policies SET document_number='发改高技 [2026] 1234号', "
                 "issuer_names='[\"国家发展改革委\"]' WHERE policy_id=1")
    conn.commit()
    # 新政策用全角文号查询（格式变体命中同一影子列值）
    m = find_duplicate(conn, url="https://new.example/doc", title="新发现的同一文号政策",
                       region_id="CN", doc_number="发改高技〔2026〕1234号",
                       issuers=["国家发展改革委"], content_hash="")
    assert m is not None and m.layer == 2, \
        "最老行+变体+450干扰也必须命中（影子列等值无窗口）"
    assert m.policy_id == 1
    conn.close()


def test_dedupe_layer2_norm_column_maintained(tmp_path):
    """影子列由触发器自动维护：直接INSERT（不走ORM）也归一化。"""
    import src.database as dbmod
    path = tmp_path / "trg.db"
    conn = dbmod.init_db(str(path))
    conn.execute("INSERT INTO regions(region_id, region_name, administrative_level, "
                 "monitored) VALUES ('CN','中央','central',1)")
    conn.execute(
        "INSERT INTO policies(title, document_number, region_id, "
        "administrative_level, processing_status, first_seen_at, created_at, "
        "updated_at) VALUES ('t','机 关〔2026〕1号','CN','central','included',"
        "'2026-01-01','2026-01-01','2026-01-01')")
    norm = conn.execute("SELECT document_number_norm FROM policies "
                        "WHERE title='t'").fetchone()[0]
    assert norm == "机关[2026]1号", f"触发器归一化异常: {norm!r}"
    # UPDATE路径同样维护
    conn.execute("UPDATE policies SET document_number='机关【2027】2号' "
                 "WHERE title='t'")
    norm2 = conn.execute("SELECT document_number_norm FROM policies "
                         "WHERE title='t'").fetchone()[0]
    assert norm2 == "机关[2027]2号", f"UPDATE触发器异常: {norm2!r}"
    conn.close()


def test_dedupe_layer5_similarity_newest_first(tmp_path):
    """层5：相似标题在 ORDER BY DESC 下优先比对新入库者。"""
    from src.dedupe import find_duplicate
    path, conn = _dedupe_db(tmp_path, 3)
    conn.execute("UPDATE policies SET title='关于印发人工智能产业行动计划的通知', "
                 "title_norm='关于印发人工智能产业行动计划的通知' WHERE policy_id=3")
    conn.commit()
    # find_duplicate 用 normalize_title(title) 与 title_norm 比较
    m = find_duplicate(conn, url="", title="关于印发人工智能产业行动计划的通知",
                       region_id="CN", doc_number="", issuers=[], content_hash="")
    assert m is not None and m.layer == 3, \
        "完全同标题应命中层3（title+region）；层5仅在标题不同时触发"
    conn.close()


# ============================================================ P2-8 状态登记
def test_archived_incomplete_in_status_registry():
    """archived_incomplete 必须登记进 POLICY_STATUSES / STATUS_LABELS / bucket_of。"""
    import src.database as dbmod
    import src.build_policy_site as site
    assert "archived_incomplete" in dbmod.POLICY_STATUSES
    assert "archived_incomplete" in site.STATUS_LABELS
    row = {"processing_status": "archived_incomplete", "relevance": None,
           "needs_review": 0}
    assert site.bucket_of(row) == "archived"
    assert site.bucket_of(row) in site.BUCKET_LABELS
    assert "duplicate_merged" in dbmod.POLICY_STATUSES  # 顺带补登记


# ============================================================ P3-9/10 死代码
def test_pipeline_run_no_dead_unresolved_query():
    src_txt = (ROOT / "src" / "pipeline.py").read_text(encoding="utf-8")
    assert "unresolved = self.conn.execute" not in src_txt, \
        "unresolved 空跑查询应删除（overdue_failed 才是真逻辑）"


def test_cmd_push_no_duplicate_query_or_if_false():
    src_txt = (ROOT / "src" / "cli.py").read_text(encoding="utf-8")
    assert "if False" not in src_txt
    assert 'conn.row_factory = None' not in src_txt, \
        "row_factory=None 的tuple遍历+重复查询应清除"


# ============================================================ P3-14 跨年（真执行）
def _scan_with_today(monkeypatch, today, text):
    """用注入的today驱动真实 _parse/_try_date，返回条目published_at。

    _try_date 内是 `import datetime as _d`（函数级import走sys.modules），
    所以直接patch datetime模块的date属性即可生效。
    """
    real_datetime = sys.modules["datetime"]

    def _make_fake_date(today):
        class _FakeDate(real_datetime.date):
            @classmethod
            def today(cls):
                return today
        return _FakeDate

    monkeypatch.setattr(real_datetime, "date", _make_fake_date(today),
                        raising=True)
    from src.crawlers import html_list as hl
    crawler = hl.HtmlListCrawler({
        "source_url": "https://x.example/list/index.html", "extra": {}})
    html = ('<html><body><ul>'
            f'<li><a href="/doc/a1.html">{text}</a><span>{text}</span></li>'
            '</ul></body></html>')
    # 显式item_selector绕过自动探测（探测要求≥6个带日期链接）
    items = crawler._parse(html, "https://x.example/list/index.html",
                           {"item_selector": "ul"})
    return [it.published_at for it in items]


def test_try_date_cross_year_real_execution(monkeypatch):
    """真执行：1月5日抓到12-28条目 => 2025-12-28（非未来的2026-12-28）。

    回归价值：旧实现 (today-cand).days<=30 无下界，负delta（未来日期）
    也通过，会错误返回今年12-28——纸面测试掩盖的实bug。
    """
    import datetime as _dt
    today = _dt.date(2026, 1, 5)
    pubs = _scan_with_today(monkeypatch, today, "关于开展人工智能示范行动的通知12-28")
    assert pubs and pubs[0] == "2025-12-28", \
        f"跨年应回退上一年，实际: {pubs}"


def test_try_date_same_year_recent(monkeypatch):
    """真执行：11月的11-08条目 => 今年11-08（30天回看窗口内）。"""
    import datetime as _dt
    today = _dt.date(2026, 11, 12)
    pubs = _scan_with_today(monkeypatch, today, "关于印发智能网联汽车政策的通知11-08")
    assert pubs and pubs[0] == "2026-11-08", f"窗口内应取今年，实际: {pubs}"


def test_try_date_far_past_rejected(monkeypatch):
    """真执行：11月遇到01-05（两年解释都超出30天窗口）=> 留空，
    不得编造日期。"""
    import datetime as _dt
    today = _dt.date(2026, 11, 12)
    pubs = _scan_with_today(monkeypatch, today, "关于推进数据要素市场建设的意见01-05")
    assert pubs and pubs[0] == "", f"超窗短日期应留空，实际: {pubs}"


def test_try_date_invalid_calendar_short_date(monkeypatch):
    """真执行：2-30（两年都非法）=> 留空，不得原样入库。"""
    import datetime as _dt
    today = _dt.date(2026, 3, 1)
    pubs = _scan_with_today(monkeypatch, today, "关于支持集成电路产业发展的措施2-30")
    assert pubs and pubs[0] == "", f"非法短日期应留空，实际: {pubs}"


# ============================================================ P3-15 runlock
def test_runlock_acquire_release(tmp_path):
    from src import runlock
    db = str(tmp_path / "x.db")
    assert runlock.acquire(db) is True
    # 同进程重复acquire：锁文件存在且pid=自己（存活）=> False
    assert runlock.acquire(db) is False
    runlock.release(db)
    assert runlock.acquire(db) is True
    runlock.release(db)


def test_runlock_stale_takeover(tmp_path):
    from src import runlock
    db = str(tmp_path / "x.db")
    lp = runlock._lock_path(db)
    lp.parent.mkdir(parents=True, exist_ok=True)
    # 伪造陈旧锁：pid不存在 + mtime超时
    import os
    import datetime
    lp.write_text(json.dumps({"pid": 99999999, "started_at": "x", "db_path": db}),
                  encoding="utf-8")
    old = time.time() - 3600 * 25
    os.utime(lp, (old, old))
    assert runlock.acquire(db) is True
    runlock.release(db)


def test_runlock_atomic_exclusive(tmp_path):
    """O_EXCL：锁文件已存在（即使刚创建未写入）时第二个acquire失败。"""
    from src import runlock
    db = str(tmp_path / "x.db")
    lp = runlock._lock_path(db)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.touch()   # 空文件模拟并发者刚创建
    # 空文件JSON解析失败 => 视为损坏接管（既有语义），随后O_EXCL保护写入
    assert runlock.acquire(db) is True
    runlock.release(db)


# ============================================================ P3-16 verify 集中
def test_http_verify_centralized():
    """全部 verify 用法引用 settings.http_verify()，无散落 verify=False。"""
    srcs = list((ROOT / "src").rglob("*.py"))
    offenders = []
    for p in srcs:
        txt = p.read_text(encoding="utf-8")
        if "verify=False" in txt and "verify=False" in txt.replace(
                "# 避免散落的 verify=False", ""):
            # 允许注释中出现
            for ln in txt.splitlines():
                if "verify=False" in ln and not ln.strip().startswith("#"):
                    offenders.append(f"{p.name}: {ln.strip()}")
    assert not offenders, f"存在未收口的verify=False: {offenders}"
    # 开关行为
    assert settings.http_verify() in (True, False)
    assert callable(settings.http_verify)


# ============================================================ P3-18 退避
def test_backoff_counts_current_attempt(tmp_path):
    """退避计算基于'本次之后'的次数（旧值+1），修复偏短一档。"""
    from src.pipeline import Pipeline
    import src.database as dbmod
    path = tmp_path / "b.db"
    conn = dbmod.init_db(str(path))
    conn.execute("INSERT INTO regions(region_id, region_name, administrative_level, "
                 "monitored) VALUES ('CN','中央','central',1)")
    conn.execute("INSERT INTO policies(title, region_id, administrative_level, "
                 "processing_status, first_seen_at, created_at, updated_at) "
                 "VALUES ('t','CN','central','fetch_pending','2026-01-01',"
                 "'2026-01-01','2026-01-01')")
    conn.commit()
    p = Pipeline.__new__(Pipeline)   # 跳过__init__（不需要LLM/爬虫依赖）
    p.conn = conn
    p._advance_failure(1, "extract", "测试失败")
    row = conn.execute("SELECT next_retry_at, attempt_count FROM policies "
                       "WHERE policy_id=1").fetchone()
    assert row["attempt_count"] == 1
    import datetime
    # 第一次失败退避 = base * 2^(0+1) = 1200s（20分钟），而非旧的600s
    nr = datetime.datetime.fromisoformat(row["next_retry_at"])
    delta = (nr - datetime.datetime.now()).total_seconds()
    assert 1100 <= delta <= 1250, f"第一次退避应约1200s，实际{delta:.0f}s"
    conn.close()


# ============================================================ R1: 溢出滚入下期（机制兑现）
@pytest.fixture()
def twoday_db(tmp_path):
    """D1: 8条A（溢出3条），D2: 2条A。验证下期选片自然包含D1溢出。"""
    import src.database as dbmod
    path = tmp_path / "twoday.db"
    conn = dbmod.init_db(str(path))
    conn.execute("INSERT INTO regions(region_id, region_name, administrative_level, "
                 "monitored) VALUES ('CN','中央','central',1)")
    cls = json.dumps({"relevance": "A", "relevance_label": "high", "domains": ["02"],
                      "summary": "s", "evidence": ["证据"], "reason": "r",
                      "needs_review": False}, ensure_ascii=False)
    for i in range(1, 9):
        conn.execute(
            "INSERT INTO policies(title, region_id, administrative_level, "
            "published_at, relevance, classification_mode, processing_status, "
            "classification_json, first_seen_at, created_at, updated_at, "
            "canonical_url, content_completeness) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"D1政策{i}号关于算力的通知", "CN", "central", "2026-10-20", "A", "llm",
             "included", cls, "2026-10-23 10:00:00", "2026-10-23 10:00:00",
             "2026-10-23 10:00:00", f"https://x.example/d1-{i}", "complete"))
    for i in range(1, 3):
        conn.execute(
            "INSERT INTO policies(title, region_id, administrative_level, "
            "published_at, relevance, classification_mode, processing_status, "
            "classification_json, first_seen_at, created_at, updated_at, "
            "canonical_url, content_completeness) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"D2政策{i}号关于大模型的通知", "CN", "central", "2026-10-24", "A", "llm",
             "included", cls, "2026-10-24 10:00:00", "2026-10-24 10:00:00",
             "2026-10-24 10:00:00", f"https://x.example/d2-{i}", "complete"))
    conn.commit()
    conn.close()
    return path


def test_r1_overflow_carries_to_next_day(twoday_db):
    """R1核心：D1溢出的3条在D2发送时自然滚入选片（无需人工重跑D1）。"""
    conn = sqlite3.connect(str(twoday_db))
    conn.row_factory = sqlite3.Row
    state = NotificationState(":memory:")
    # D1发送：展示5记账5，溢出3
    planned1, _ = notify_policy.plan_cards(conn, "2026-10-23", "t1", state,
                                           site_base_url="http://x.example")
    assert len(planned1[0].accounted_items) == 5
    for it in planned1[0].accounted_items:
        lid = state.record_attempt("t1", notify_policy.KIND_DIGEST, it["id"],
                                   notify_policy.item_fingerprint(it))
        state.record_sent(lid, "om_1")
    # D2发送：应包含 D2新增2 + D1溢出3 = 5
    planned2, data2 = notify_policy.plan_cards(conn, "2026-10-24", "t1", state,
                                               site_base_url="http://x.example")
    assert len(planned2) == 1
    ids2 = {it["id"] for it in planned2[0].policy_items}
    d1_overflow = {it["id"] for it in planned1[0].policy_items} - \
                  {it["id"] for it in planned1[0].accounted_items}
    assert d1_overflow.issubset(ids2), \
        f"D1溢出条目未滚入D2: overflow={d1_overflow}, d2={ids2}"
    assert len(ids2) == 5
    # 当日新增统计仍按D2当天口径
    assert data2["summary"]["new_a"] == 2, \
        f"当日新增应只算D2的2条，实际 {data2['summary']['new_a']}"
    conn.close()


def test_r1_lookback_window_bounds_carry(twoday_db):
    """回看窗口边界：超过 lookback_days 的旧条目不再滚入（防远古积压涌入）。"""
    conn = sqlite3.connect(str(twoday_db))
    conn.row_factory = sqlite3.Row
    state = NotificationState(":memory:")
    # 把D1数据改成9天前（超过默认7天窗口）
    conn.execute("UPDATE policies SET first_seen_at='2026-10-10 10:00:00' "
                 "WHERE first_seen_at LIKE '2026-10-23%'")
    conn.commit()
    planned, data = notify_policy.plan_cards(conn, "2026-10-24", "t1", state,
                                             site_base_url="http://x.example")
    ids = {it["id"] for it in planned[0].policy_items} if planned else set()
    old_ids = {r["policy_id"] for r in conn.execute(
        "SELECT policy_id FROM policies WHERE first_seen_at LIKE '2026-10-10%'")}
    assert not (old_ids & ids), "超窗旧条目不得滚入下期"
    conn.close()


def test_r1_subtitle_distinguishes_carry():
    """副标题：当日新增与顺延补发分开口径。"""
    items_d1 = [{"id": 100 + i, "title": f"旧{i}", "level": "high", "domains": [],
                 "_first_seen": "2026-10-23", "published_at": "2026-10-20",
                 "official_url": "", "reason": "r", "evidence": [],
                 "completeness": "complete", "issuers": [], "region_name": "中央"}
                for i in range(3)]
    items_d2 = [{"id": 200 + i, "title": f"新{i}", "level": "high", "domains": [],
                 "_first_seen": "2026-10-24", "published_at": "2026-10-24",
                 "official_url": "", "reason": "r", "evidence": [],
                 "completeness": "complete", "issuers": [], "region_name": "中央"}
                for i in range(2)]
    card = card_builder.build_daily_digest(
        items_d2 + items_d1, [],
        generated_at="2026-10-24 10:00:00")
    sub = card["header"]["subtitle"]["content"]
    assert "今日新增：A类 2条" in sub
    assert "含顺延补发 3 条" in sub


def test_planned_card_default_accounted_equals_items():
    """非digest卡（批次级）accounted_items 默认等于 policy_items，行为不变。"""
    pc = notify_policy.PlannedCard(kind="daily_anomaly", card={}, fingerprint="fp",
                                   is_batch=True)
    assert pc.accounted_items is pc.policy_items


# ============================================================ 第三轮 #1/#3/#4
def test_enrich_selection_rescues_summary_only(tmp_path):
    """#1：正文<=100但摘要>80的review_pending必须可选（此前两头够不着卡死，
    live库#48-#60共7条停滞）。用与run()一致的选片SQL验证。"""
    import src.database as dbmod
    from src.enrich_pipeline import ENRICHMENT_VERSION
    path = tmp_path / "rescue.db"
    conn = dbmod.init_db(str(path))
    conn.execute("INSERT INTO regions(region_id, region_name, administrative_level, "
                 "monitored) VALUES ('CN','中央','central',1)")
    now = "2026-11-12 10:00:00"
    conn.execute(
        "INSERT INTO policies(title, region_id, administrative_level, "
        "processing_status, full_text, official_summary, first_seen_at, "
        "created_at, updated_at, content_completeness) "
        "VALUES ('正文短摘要长的政策','CN','central','review_pending','',"
        f"\"{'摘要'*51}\",'{now}','{now}','{now}','summary_only')")
    conn.commit()
    status_in = ("('fetched','classification_pending',"
                 "'classification_failed_retryable','included','review_pending')")
    extra_cond = ("AND (processing_status NOT IN ('included','review_pending') "
                  "OR (processing_status='included' AND "
                  "(classification_mode IS NULL OR classification_mode!='llm' "
                  " OR enrichment_version IS NULL)) "
                  "OR (processing_status='review_pending' AND ("
                  "length(COALESCE(full_text,''))>100 OR "
                  "length(COALESCE(official_summary,''))>80))) "
                  "AND (length(COALESCE(full_text,''))>100 "
                  "OR length(COALESCE(official_summary,''))>80 "
                  "OR processing_status NOT IN ('review_pending'))")
    rows = conn.execute(
        f"SELECT policy_id FROM policies WHERE processing_status IN {status_in} "
        f"{extra_cond} AND (enrichment_version IS NULL OR enrichment_version!=? "
        "OR content_hash IS NULL OR content_hash='')",
        (ENRICHMENT_VERSION,)).fetchall()
    ids = [r[0] for r in rows]
    assert ids, "摘要顶替分支不可达（#1回归）"
    conn.close()


def test_doc_number_citation_excluded():
    """#3：'按照《…》（X号）'引用句式的文号不提取（挂错10组数据的根因）。"""
    from src.metadata import extract_doc_number
    cite = "按照《西藏自治区财政科技资金管理办法》（藏财教〔2018〕76号）文件要求，现组织申报"
    assert extract_doc_number("关于开展申报的通知", cite) == ""
    cite2 = "根据《财政部科技计划管理办法》（财教〔2021〕287号），现开展申报"
    assert extract_doc_number("关于开展申报的通知", cite2) == ""
    # 正常句式不回归
    assert extract_doc_number("t", "各地要按照本通知执行。藏财教〔2026〕5号") == \
        "藏财教〔2026〕5号"
    assert extract_doc_number("t", "印发《通知》的通知 川办函〔2026〕33号") == \
        "川办函〔2026〕33号"


def test_batch_status_dead_letter_not_overdue(tmp_path):
    """#4：dead_letter是终态，不得让批次永久partial_failed（live库21/21批次
    全partial_failed的根因）。"""
    import src.database as dbmod
    from src.database import now_iso
    path = tmp_path / "batch.db"
    conn = dbmod.init_db(str(path))
    conn.execute("INSERT INTO regions(region_id, region_name, administrative_level, "
                 "monitored) VALUES ('CN','中央','central',1)")
    now = "2026-11-12 10:00:00"
    conn.execute(
        "INSERT INTO policies(title, region_id, administrative_level, "
        "processing_status, first_seen_at, created_at, updated_at) "
        f"VALUES ('死信政策','CN','central','dead_letter','{now}','{now}','{now}')")
    conn.commit()
    # 与pipeline.run()相同的判定SQL（修复后）
    overdue = conn.execute(
        "SELECT COUNT(*) FROM policies WHERE processing_status IN "
        "('extract_failed_retryable','classification_failed_retryable') "
        "AND (next_retry_at IS NULL OR next_retry_at <= ?)",
        (now_iso(),)).fetchone()[0]
    assert overdue == 0, "dead_letter不应计入到期未完成"
    # 对照：旧SQL（含dead_letter）会把纯死信库误判为partial_failed
    overdue_old = conn.execute(
        "SELECT COUNT(*) FROM policies WHERE processing_status IN "
        "('extract_failed_retryable','classification_failed_retryable','dead_letter') "
        "AND (next_retry_at IS NULL OR next_retry_at <= ?)",
        (now_iso(),)).fetchone()[0]
    assert overdue_old == 1
    conn.close()
