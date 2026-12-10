# -*- coding: utf-8 -*-
"""静态站点生成 + 飞书通知 测试套件（新增功能第十二轮）。

覆盖：
1. 站点生成：幂等（字节级一致）、只读（不改政策库）、数据拆分、状态分桶；
2. 卡片构造：四类卡、证据标注、超限提示、官方原文按钮始终可用、
   site_base_url未配置时不加详情按钮、markdown转义；
3. 通知状态库：记账、去重（sent不重发/失败可重试/mock独立）、指纹变更再通知；
4. mock发送：成功记账、失败重试语义；
5. XSS/URL防护：非法URL不渲染、markdown注入转义。

全部使用临时库与临时目录，绝不触碰 data/policies_live.db。
"""
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import build_policy_site, notify_policy
from src.feishu import cards as card_builder
from src.feishu.client import (MockTransport, PermanentError, TransientError,
                               fetch_tenant_token, send_message)
from src.feishu.targets import Settings, Target, TargetConfigError, load_settings
from src.notify_policy import NotificationState

# ---------------------------------------------------------------- 测试库
@pytest.fixture()
def test_db(tmp_path):
    """构造最小但结构完整的政策测试库（v4 schema）。"""
    import src.database as dbmod
    path = tmp_path / "policies_test.db"
    conn = dbmod.init_db(str(path))
    conn.execute("INSERT INTO regions(region_id, region_name, administrative_level, "
                 "monitored) VALUES ('CN','中央','central',1),"
                 "('BJ','北京市','province',1),('GS','甘肃省','province',1)")
    conn.execute("INSERT INTO departments(department_name, region_id) "
                 "VALUES ('工业和信息化部','CN')")
    conn.execute("INSERT INTO sources(source_id, department_id, region_id, column_name, "
                 "source_url, source_type, collection_method, verification_status, "
                 "source_key) VALUES (1,1,'CN','工信部-文件发布','https://miit.example/x',"
                 "'P1','html','verified','CN-MIIT-WJFB'),"
                 "(2,NULL,'GS','甘肃-政策文件','https://gs.example/y','P1','html',"
                 "'failed','GS-ZFWJ')")
    now = "2026-10-23 10:00:00"
    cls = json.dumps({"relevance": "A", "relevance_label": "high", "domains": ["02"],
                      "summary": "算力券补贴政策", "evidence": ["原文证据一：开展算力券补贴"],
                      "reason": "含实质性AI算力措施", "needs_review": False},
                     ensure_ascii=False)
    conn.executescript(f"""
    INSERT INTO crawl_batches(batch_id, started_at, finished_at, trigger, status)
    VALUES (1, '{now}', '{now}', 'daily', 'partial_failed');
    INSERT INTO crawl_logs(batch_id, source_id, run_at, items_found, items_new,
    candidates, failed, failure_reason)
    VALUES (1, 1, '{now}', 10, 3, 1, 0, ''),
           (1, 2, '{now}', 0, 0, 0, 1, 'ReadTimeout: timeout');
    INSERT INTO policies(policy_id, title, region_id, administrative_level,
      published_at, relevance, classification_mode, processing_status,
      classification_json, first_seen_at, created_at, updated_at,
      canonical_url, needs_review, content_completeness, last_error)
    VALUES
      (11, '关于开展普惠算力专项行动的通知', 'CN', 'central', '2026-10-20', 'A', 'llm',
       'included', '{cls}', '{now}', '{now}', '{now}',
       'https://miit.example/x/doc1', 0, 'complete', NULL),
      (12, '某市AI产业基金管理办法', 'BJ', 'province', '2026-10-21', 'B', 'llm',
       'included', '{cls}', '{now}', '{now}', '{now}',
       'https://bj.example/doc2', 0, 'complete', NULL),
      (13, '待确认的智能机器人征求意见稿', 'BJ', 'province', NULL, NULL, NULL,
       'classification_pending', NULL, '{now}', '{now}', '{now}', NULL, 0, NULL,
       NULL),
      (14, '正文失败的算力政策', 'CN', 'central', '2026-10-01', NULL, NULL,
       'extract_failed_retryable', NULL, '{now}', '{now}', '{now}', NULL, 1,
       'attachment_failed', '附件提取失败'),
      (15, '已排除的非AI政策', 'CN', 'central', '2026-09-01', 'C', 'llm',
       'excluded', NULL, '{now}', '{now}', '{now}', NULL, 0, 'complete', NULL);
    INSERT INTO policy_domains(policy_id, domain_id, is_primary)
    VALUES (11, '02', 1), (12, '03', 1);
    INSERT INTO policy_departments(policy_id, department_id, is_lead)
    VALUES (11, 1, 1);
    INSERT INTO policy_sources(policy_id, source_id, discovered_url, discovered_at,
    is_canonical) VALUES (11, 1, 'https://miit.example/x/doc1', '{now}', 1),
    (13, 1, 'https://miit.example/x/doc3', '{now}', 0);
    """)
    conn.commit()
    conn.close()
    return path


@pytest.fixture()
def site_out(tmp_path):
    return tmp_path / "site"


# ================================================================ 站点生成
def test_site_build_idempotent_and_layout(test_db, site_out):
    out1 = build_policy_site.build_site(db_path=test_db, out_dir=site_out)
    files1 = _snapshot(out1)
    assert (out1 / "manifest.json").exists()
    assert (out1 / "policies" / "index.json").exists()
    assert (out1 / "policies" / "11.json").exists()
    assert (out1 / "stats" / "summary.json").exists()
    assert (out1 / "stats" / "coverage.json").exists()
    assert (out1 / "runs" / "latest.json").exists()
    # 排除的政策不出详情
    assert not (out1 / "policies" / "15.json").exists()
    build_policy_site.build_site(db_path=test_db, out_dir=site_out)
    assert _snapshot(out1) == files1, "重复生成必须字节级一致"


def test_site_readonly_on_policy_db(test_db, site_out):
    before = _file_hash(test_db)
    build_policy_site.build_site(db_path=test_db, out_dir=site_out)
    assert _file_hash(test_db) == before, "站点生成绝不修改政策库文件"


def test_site_bucket_separation(test_db, site_out):
    build_policy_site.build_site(db_path=test_db, out_dir=site_out)
    idx = json.loads((site_out / "policies" / "index.json").read_text(encoding="utf-8"))
    buckets = {p["id"]: p["bucket"] for p in idx["policies"]}
    assert buckets == {11: "A", 12: "B", 13: "classify", 14: "review"}
    summary = json.loads((site_out / "stats" / "summary.json").read_text(encoding="utf-8"))
    c = summary["counts"]
    assert c["included_a"] == 1 and c["included_b"] == 1
    assert c["excluded_total"] == 1 and c["policies_total"] == 4
    # 概念区分：发现记录/政策候选/正式政策数字分开
    assert "discovered_total" in c and "candidates_pending" in c
    # v4互斥口径：抓取重试与完整性异常分列
    assert "fetch_retry" in c and "anomaly_total" in c
    assert "anomaly_in_review" in c and "anomaly_in_fetch_retry" in c


def test_site_summary_field_separation(test_db, site_out):
    """v4：summary（LLM摘要）/ official_excerpt（官方摘录）/ reason（相关性理由）
    三字段互不顶替；列表截断约160字。"""
    build_policy_site.build_site(db_path=test_db, out_dir=site_out)
    idx = json.loads((site_out / "policies" / "index.json").read_text(encoding="utf-8"))
    p11 = next(p for p in idx["policies"] if p["id"] == 11)
    # 测试库policies(11)无official_summary，摘要只来自LLM summary
    assert p11["summary"] == "算力券补贴政策"
    assert p11["reason"] == "含实质性AI算力措施"
    assert p11.get("official_excerpt", "") == ""
    # 摘要与摘录都不超过截断上限（160+省略号）
    assert len(p11["summary"]) <= 161


def test_site_cleans_stale_details(test_db, site_out):
    build_policy_site.build_site(db_path=test_db, out_dir=site_out)
    stale = site_out / "policies" / "9999.json"
    stale.write_text("{}", encoding="utf-8")
    build_policy_site.build_site(db_path=test_db, out_dir=site_out)
    assert not stale.exists(), "已不存在的详情文件必须被清理"


def test_site_detail_evidence_fields(test_db, site_out):
    build_policy_site.build_site(db_path=test_db, out_dir=site_out)
    detail = json.loads((site_out / "policies" / "11.json").read_text(encoding="utf-8"))
    assert detail["evidence"] == ["原文证据一：开展算力券补贴"]
    assert detail["official_url"] == "https://miit.example/x/doc1"
    assert detail["issuers"] == ["工业和信息化部"]
    d13 = json.loads((site_out / "policies" / "13.json").read_text(encoding="utf-8"))
    assert d13["bucket"] == "classify" and d13["evidence"] == []
    assert d13["pending_reason"], "待确认记录必须给出状态原因"


def test_site_coverage_gansu_uncovered(test_db, site_out):
    build_policy_site.build_site(db_path=test_db, out_dir=site_out)
    cov = json.loads((site_out / "stats" / "coverage.json").read_text(encoding="utf-8"))
    gs = next(r for r in cov["regions"] if r["region"]["id"] == "GS")
    assert gs["status"] == "uncovered"
    assert cov["totals"]["uncovered"] == 1
    # 观察期不足：stable标记为observing
    assert all(s["stable_7d"] == "observing" for s in gs["sources"])


def test_site_runs_latest(test_db, site_out):
    build_policy_site.build_site(db_path=test_db, out_dir=site_out)
    runs = json.loads((site_out / "runs" / "latest.json").read_text(encoding="utf-8"))
    assert runs["batch"]["batch_id"] == 1
    assert len(runs["failures"]) == 1 and "ReadTimeout" in runs["failures"][0]["reason"]


# ================================================================ 卡片构造
def _summary():
    return {"date": "2026-10-23", "generated_at": "2026-10-23 10:00:00",
            "new_a": 2, "new_b": 1, "new_pending": 20, "failed_sources": 1,
            "need_human": 3}


def _item(**kw):
    base = {"id": 11, "title": "测试政策《算力》通知", "region_name": "中央",
            "issuers": ["工业和信息化部"], "published_at": "2026-10-20",
            "level": "high", "reason": "含AI算力措施",
            "evidence": ["原文证据一"], "domains": ["算力与基础设施"], "tags": [],
            "completeness": "complete", "completeness_label": "正文完整",
            "official_url": "https://miit.example/x/doc1"}
    base.update(kw)
    return base


# ============================================================ v2 单卡AB合并日报
def _digest(a=None, b=None, **kw):
    return card_builder.build_daily_digest(a or [], b or [], **kw)


def test_digest_both_a_and_b_single_card():
    """1. 同时有A和B：只生成一张卡片，两分区齐备。"""
    card = _digest([_item()], [_item(id=12, title="B政策")],
                   generated_at="2026-11-12 10:00:00")
    assert card is not None
    flat = json.dumps(card, ensure_ascii=False)
    assert "A类｜直接相关" in flat and "B类｜重要关联" in flat
    assert "今日新增：A类 1条 · B类 1条" == card["header"]["subtitle"]["content"]


def test_digest_only_a():
    """2. 只有A：单卡仅含A区域。"""
    card = _digest([_item()], [])
    flat = json.dumps(card, ensure_ascii=False)
    assert "A类｜直接相关" in flat and "B类｜重要关联" not in flat
    assert card["header"]["subtitle"]["content"] == "今日新增：A类 1条"


def test_digest_only_b():
    """3. 只有B：单卡仅含B区域。"""
    card = _digest([], [_item()])
    flat = json.dumps(card, ensure_ascii=False)
    assert "B类｜重要关联" in flat and "A类｜直接相关" not in flat
    assert card["header"]["subtitle"]["content"] == "今日新增：B类 1条"


def test_digest_empty_returns_none():
    """4. A/B都为空：不生成普通日报卡片。"""
    assert _digest([], []) is None


def test_digest_header_and_footer_clean():
    """18. 卡片不出现pending/anomaly/运维内容；头部标题带日期。"""
    card = _digest([_item()], [], generated_at="2026-11-12 12:04:33",
                   site_base_url="http://policy.example.com")
    flat = json.dumps(card, ensure_ascii=False)
    assert "AI产业政策简报 · 11月12日" == card["header"]["title"]["content"]
    assert "数据更新：2026-11-12 12:04" in flat
    # 只检查读者可见的文本内容（排除size:"medium"等组件属性）
    texts = json.dumps(card["header"], ensure_ascii=False) + \
        "".join(e.get("content", "") for e in card["body"]["elements"]
                if e.get("tag") == "markdown") + \
        "".join(e.get("header", {}).get("title", {}).get("content", "")
                for e in card["body"]["elements"]
                if e.get("tag") == "collapsible_panel") + \
        "".join(e.get("text", {}).get("content", "")
                for e in card["body"]["elements"] if e.get("tag") == "button")
    for bad in ("待确认", "失败来源", "需人工", "批次", "partial_failed",
                "high", "medium", "glm-", "为什么"):
        assert bad not in texts, f"卡片文本不应包含{bad}"


def _panel_texts(card):
    """提取collapsible_panel正文的便捷函数。"""
    out = []
    for e in card["body"]["elements"]:
        if e.get("tag") == "collapsible_panel":
            out.append(" ".join(sub.get("text", {}).get("content", "")
                                for sub in e.get("elements", [])))
    return out


def test_digest_no_reason_rendered():
    """字段纪律：reason/screen_reason不进卡片。"""
    card = _digest([_item(reason="为什么关注XYZ", screen_reason="标题命中")], [])
    flat = json.dumps(card, ensure_ascii=False)
    assert "为什么关注XYZ" not in flat and "标题命中" not in flat


def test_digest_pending_and_anomaly_not_in_daily(test_db):
    """5/6. 待确认与异常存在但不出现在计划卡片中。"""
    conn = sqlite3.connect(str(test_db))
    conn.row_factory = sqlite3.Row
    state = NotificationState(":memory:")
    planned, data = notify_policy.plan_cards(conn, "2026-10-23", "t1", state,
                                             site_base_url="http://x.example")
    assert len(planned) == 1
    assert planned[0].kind == notify_policy.KIND_DIGEST
    flat = json.dumps(planned[0].card, ensure_ascii=False)
    assert "待确认" not in flat and "失败" not in flat and "ReadTimeout" not in flat
    conn.close()


def test_digest_overflow_count():
    """7. 超过5条时正确计算溢出N条（A3+B2=5展示，余量=总数-展示）。
    对抗审查P1-2整改：溢出文案不再暗示已送达，改为'顺延至下期推送'。"""
    a = [_item(id=i, title=f"A政策{i}") for i in range(5)]
    b = [_item(id=10 + i, title=f"B政策{i}") for i in range(4)]
    card = _digest(a, b)
    flat = json.dumps(card, ensure_ascii=False)
    # A取3、B取2，未展示 = (5-3)+(4-2) = 4（R1：文案承诺由机制兑现）
    assert "其余 4 条将顺延至下期简报自动推送" in flat


def test_digest_slot_reallocation():
    """8. 某类不足时名额互补：A只有1条，B可占满至总数5。"""
    a = [_item(id=1)]
    b = [_item(id=10 + i, title=f"B政策{i}") for i in range(6)]
    slots = card_builder.allocate_slots(a, b, None)
    assert slots == {"a_take": 1, "b_take": 4}  # 1+4=5 不超total
    card = _digest(a, b)
    flat = json.dumps(card, ensure_ascii=False)
    assert "其余 2 条将顺延至下期简报自动推送" in flat  # 6-4=2


def test_digest_domain_tags_max3_plus_n():
    """9. 领域标签最多3个并生成+N（另有A区标题1个text_tag）。"""
    item = _item(domains=["技术研发与创新支持", "算力与基础设施",
                          "科技金融与产业支持", "数据资源与AI安全治理"])
    card = _digest([item], [])
    flat = json.dumps(card, ensure_ascii=False)
    assert flat.count("<text_tag") == 5  # A区标题1 + 3领域 + 1个+N
    assert "+1</text_tag>" in flat


def test_digest_domain_short_names():
    """10. 领域短名映射正确。"""
    for full, short in [("技术研发与创新支持", "技术研发"),
                        ("算力与基础设施", "算力基建"),
                        ("科技金融与产业支持", "科技金融"),
                        ("数据资源与AI安全治理", "数据治理"),
                        ("数据与安全治理", "数据治理"),
                        ("AI+应用与技术扩散", "AI+应用"),
                        ("AI+行业应用", "AI+应用"),
                        ("未知领域X", "其他")]:
        assert f">{short}<" in card_builder.domain_tag(full), full


def test_digest_single_evidence():
    """11. 只展示一段证据。"""
    card = _digest([_item(evidence=["证据一", "证据二"])], [])
    flat = json.dumps(card, ensure_ascii=False)
    assert "证据一" in flat and "证据二" not in flat


def test_digest_evidence_truncated():
    """12. 证据超150字安全截断（存于collapsible_panel正文）。"""
    ev = "长" * 200
    card = _digest([_item(evidence=[ev])], [])
    texts = _panel_texts(card)
    assert len(texts) == 1
    assert texts[0].endswith("…") and len(texts[0]) == 150


def test_digest_missing_evidence_placeholder():
    """13. 证据缺失不编造不报错。"""
    card = _digest([_item(evidence=[])], [])
    flat = json.dumps(card, ensure_ascii=False)
    assert "原文依据暂未提取" in flat


def test_digest_official_link():
    """14. URL合法生成"官方原文"按钮（behaviors.open_url）。"""
    card = _digest([_item()], [])
    flat = json.dumps(card, ensure_ascii=False)
    assert "官方原文" in flat
    assert "https://miit.example/x/doc1" in flat
    # 按钮走behaviors.open_url（ZAI-Paper验证写法）
    btns = [e for e in card["body"]["elements"] if e.get("tag") == "button"]
    assert any(b["text"]["content"] == "官方原文" and
               b["behaviors"][0]["default_url"] == "https://miit.example/x/doc1"
               for e in card["body"]["elements"]
               if e.get("tag") == "column_set"
               for col in e.get("columns", [])
               for b in col.get("elements", []) if b.get("tag") == "button")


def test_digest_bad_url_safe():
    """15. URL非法不生成危险链接。"""
    card = _digest([_item(official_url="javascript:alert(1)")], [])
    flat = json.dumps(card, ensure_ascii=False)
    assert "javascript:" not in flat
    assert "官方原文链接暂不可用" in flat


def test_digest_bottom_button_uses_site_base():
    """16. 底部按钮 = site_base_url/#/（primary_filled全宽behaviors版）。"""
    card = _digest([_item()], site_base_url="http://policy.example.com/")
    btns = [e for e in card["body"]["elements"]
            if e.get("tag") == "button" and e.get("type") == "primary_filled"]
    assert len(btns) == 1, "整卡只有一个前端主按钮"
    btn = btns[0]
    assert btn["text"]["content"] == "打开AI产业政策简报"
    assert btn["behaviors"][0]["default_url"] == "http://policy.example.com/#/"
    assert btn["width"] == "fill"


def test_send_rejects_missing_site_base_url(test_db):
    """17. 真实发送缺site_base_url明确报错（退出码2）。"""
    from src.feishu.targets import Settings, Target
    conn = sqlite3.connect(str(test_db))
    conn.row_factory = sqlite3.Row
    state = NotificationState(":memory:")
    settings_obj = Settings(app_id="cli_x", app_secret="s",
                            targets=(Target(id="g", name="g",
                                            receive_id_type="chat_id",
                                            receive_id="oc_x"),))
    code = notify_policy.send_daily(conn, "2026-10-23", settings_obj,
                                    mock=False, state=state,
                                    site_base_url="")
    assert code == 2
    conn.close()


def test_digest_preview_no_raw_tags(test_db, tmp_path):
    """19. 本地预览不显示<font>/<text_tag>源码。"""
    import subprocess
    r = subprocess.run([sys.executable, "-m", "src.make_card_preview"],
                       capture_output=True, text=True, cwd=str(ROOT))
    assert r.returncode == 0, r.stderr
    html = (ROOT / "data" / "policy_site" / "card-preview.html").read_text(
        encoding="utf-8")
    # 预览器把text_tag渲染为span；正文中不得出现未渲染源码
    assert "&lt;text_tag" not in html.split("<pre>")[0]
    assert "&lt;font" not in html.split("<pre>")[0]
    assert 'class="tt' in html  # 色块已渲染


def test_plan_digest_dedupe_and_retry(test_db):
    """20. 单卡digest的逐目标去重与重试语义。"""
    conn = sqlite3.connect(str(test_db))
    conn.row_factory = sqlite3.Row
    state = NotificationState(":memory:")
    planned, data = notify_policy.plan_cards(conn, "2026-10-23", "t1", state,
                                             site_base_url="http://x.example")
    assert len(planned) == 1
    ids = [it["id"] for it in planned[0].policy_items]
    # 记为已发送
    for it in planned[0].policy_items:
        state.record_sent(state.record_attempt(
            "t1", notify_policy.KIND_DIGEST, it["id"],
            notify_policy.item_fingerprint(it)), "om_1")
    planned2, _ = notify_policy.plan_cards(conn, "2026-10-23", "t1", state,
                                           site_base_url="http://x.example")
    assert planned2 == [], "已发送政策不重复推送"
    conn.close()


def test_anomaly_card():
    card = card_builder.build_anomaly_card(
        [{"source_key": "JS-ZCWJ", "column": "江苏-政策文件",
          "reason": "ReadTimeout"}],
        [{"source_key": "GS-ZFWJ", "column": "甘肃-政策文件"}],
        {"batch_id": 2, "started_at": "2026-10-23 11:51", "status": "partial_failed"},
        _summary())
    flat = json.dumps(card, ensure_ascii=False)
    assert "采集失败来源" in flat and "ReadTimeout" in flat
    assert "零结果来源" in flat and "甘肃-政策文件" in flat


# ============================================================ 通知状态库
def test_state_dedupe_semantics():
    state = NotificationState(":memory:")
    lid = state.record_attempt("t1", "daily_a", 11, "fp1")
    assert not state.already_sent("t1", "daily_a", 11, "fp1")
    state.record_failed(lid, "TransientError")
    assert not state.already_sent("t1", "daily_a", 11, "fp1"), "失败不算已发送"
    # 重试成功
    lid2 = state.record_attempt("t1", "daily_a", 11, "fp1")
    state.record_sent(lid2, "om_123")
    assert state.already_sent("t1", "daily_a", 11, "fp1")
    assert not state.already_sent("t2", "daily_a", 11, "fp1"), "目标隔离"
    assert not state.already_sent("t1", "daily_a", 11, "fp2"), "指纹变更可再通知"
    # mock状态不阻断真实判断
    lid3 = state.record_attempt("t1", "daily_b", 12, "fpb")
    state.record_sent(lid3, "mock_x", mock=True)
    assert not state.already_sent("t1", "daily_b", 12, "fpb")
    assert state.already_sent("t1", "daily_b", 12, "fpb", statuses=("mock",))
    # sent记录绝不降级
    lid4 = state.record_attempt("t1", "daily_a", 11, "fp1")
    assert lid4 == lid2, "已sent的记录attempt不重置状态"
    row = state.conn.execute("SELECT send_status FROM notification_log WHERE id=?",
                             (lid2,)).fetchone()
    assert row["send_status"] == "sent"


def test_plan_cards_dedupe_and_refingerprint(test_db):
    conn = sqlite3.connect(str(test_db))
    conn.row_factory = sqlite3.Row
    state = NotificationState(":memory:")
    planned, data = notify_policy.plan_cards(conn, "2026-10-23", "t1", state)
    # v2：只有一张AB合并digest卡
    kinds = [pc.kind for pc in planned]
    assert kinds == [notify_policy.KIND_DIGEST]
    assert len(planned[0].policy_items) == 2  # A1 + B1
    # 记为已发送
    for it in planned[0].policy_items:
        state.record_sent(state.record_attempt(
            "t1", notify_policy.KIND_DIGEST, it["id"],
            notify_policy.item_fingerprint(it)), "om_x")
    planned2, _ = notify_policy.plan_cards(conn, "2026-10-23", "t1", state)
    assert planned2 == [], "相同内容不得重复发送"
    conn.close()


def test_send_daily_mock_accounting(test_db):
    conn = sqlite3.connect(str(test_db))
    conn.row_factory = sqlite3.Row
    state = NotificationState(":memory:")
    target = Target(id="g1", name="测试", receive_id_type="chat_id",
                    receive_id="oc_test")
    settings_obj = Settings(app_id="cli_x", app_secret="s", targets=(target,))
    code = notify_policy.send_daily(conn, "2026-10-23", settings_obj,
                                    mock=True, state=state)
    assert code == 0
    # v2单卡：A1 + B1 = 2条mock记账（无pending/anomaly）
    assert state.stats().get("mock") == 2
    code2 = notify_policy.send_daily(conn, "2026-10-23", settings_obj,
                                     mock=True, state=state)
    assert code2 == 0
    assert state.stats().get("mock") == 2, "第二次mock发送应全部去重"
    conn.close()


# ============================================================ 飞书客户端
def test_client_mock_roundtrip():
    transport = MockTransport()
    token = fetch_tenant_token(transport, "cli_x", "secret")
    assert token == "mock-token"
    resp = send_message(transport, token, "chat_id", "oc_x",
                        card_builder.encode_content(card_builder.build_smoke_test_card()))
    assert resp.code == 0 and resp.message_id and resp.message_id.startswith("mock_msg_")
    assert len(transport.calls) == 2
    # mock只记录body字段名做形状断言；不得记录字段值（密钥安全）
    assert transport.calls[0]["body_keys"] == ["app_id", "app_secret"]
    dumped = json.dumps(transport.calls)
    assert "s_value_placeholder" not in dumped
    assert "cli_x" not in dumped, "具体凭据值不得被记录"


def test_client_retries_then_transient():
    transport = MockTransport(fail_first=99)
    with pytest.raises(Exception):
        fetch_tenant_token(transport, "cli_x", "secret", retries=2)


# ============================================================ 目标配置
def test_targets_example_file_is_placeholder():
    example = ROOT / "config" / "feishu_targets.example.yaml"
    text = example.read_text(encoding="utf-8")
    assert "REPLACE_WITH" in text, "示例文件必须使用占位符而非真实凭据"


def test_targets_missing_file_raises():
    with pytest.raises(TargetConfigError):
        load_settings(ROOT / "config" / "not_exist.yaml")


def test_gitignore_covers_local_secrets():
    gi = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "feishu_targets.local.yaml" in gi
    # 2026-12-10 迁移 GitHub：整个 data/ 目录被忽略（数据库经 data 分支
    # 快照持久化，notification_state.db 含推送游标随快照回存，不进主分支）
    assert "data/" in gi


def test_notify_yaml_has_no_secrets():
    cfg = (ROOT / "config" / "notify.yaml").read_text(encoding="utf-8")
    for bad in ("app_secret:", "APP_SECRET:"):
        assert bad not in cfg


# ============================================================ 工具
def _snapshot(root: Path) -> dict:
    out = {}
    for dp, _, fns in os.walk(root):
        for fn in fns:
            p = Path(dp) / fn
            out[str(p.relative_to(root))] = _file_hash(p)
    return out


def _file_hash(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


# ============================================================ XSS防护（前端产物）
def test_generated_json_is_payload_only(test_db, site_out):
    """生成数据必须是纯JSON结构；HTML转义责任在前端textContent（见目检）。"""
    build_policy_site.build_site(db_path=test_db, out_dir=site_out)
    idx = json.loads((site_out / "policies" / "index.json").read_text(encoding="utf-8"))
    assert isinstance(idx["policies"], list)


def test_xss_title_stays_in_text_channel(test_db, site_out):
    """标题含HTML/脚本时，详情JSON原样保存（textContent渲染天然免疫），
    但site产物中不得出现可执行的注入路径（无内联数据script标签）。"""
    conn = sqlite3.connect(str(test_db))
    conn.execute("UPDATE policies SET title='<img src=x onerror=alert(1)>攻击' "
                 "WHERE policy_id=13")
    conn.commit()
    conn.close()
    build_policy_site.build_site(db_path=test_db, out_dir=site_out)
    html = (site_out / "index.html").read_text(encoding="utf-8")
    assert "onerror" not in html, "index.html不得内联任何数据"
    detail = json.loads((site_out / "policies" / "13.json").read_text(encoding="utf-8"))
    assert "<img" in detail["title"]  # 原样保存，由前端textContent安全渲染
