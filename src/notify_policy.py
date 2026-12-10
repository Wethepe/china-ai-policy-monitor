# -*- coding: utf-8 -*-
"""通知选片、状态记账与发送编排（本项目独立实现）。

原则（任务书第六节）：
- 通知状态写独立库 data/notification_state.db，绝不改 policies_live.db；
- 只有飞书接口明确返回成功才标记 sent；失败绝不标记成功；
- 已成功发送的相同内容（同 target/kind/指纹）不再重复发送；
- 单卡失败只重试失败部分，单目标失败不影响其他目标；
- 内容变更 → 指纹变化 → 允许再次通知（等效新内容版本）；
- mock 模式记账为 mock 状态，不产生 sent，绝不阻断后续真实发送。
"""
from __future__ import annotations

import datetime
import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from src import settings
from src.feishu import cards as card_builder
from src.feishu.client import (AuthError, FeishuError, MockTransport,
                               fetch_tenant_token, send_message)

ROOT = settings.PROJECT_ROOT
STATE_DB_DEFAULT = ROOT / "data" / "notification_state.db"

KIND_A = "daily_a"          # 旧类型（历史记账兼容保留）
KIND_B = "daily_b"          # 旧类型（历史记账兼容保留）
KIND_PENDING = "daily_pending"      # 已不进入普通日报
KIND_ANOMALY = "daily_anomaly"      # 已不进入普通日报（构造函数留作内部调试）
KIND_DIGEST = "daily_ab_digest"     # v2：单张A/B合并简报卡

BATCH_POLICY_ID = 0  # 批次级卡片（异常摘要）在状态库中的哨兵policy_id

# 残留缺口R1：选片回看窗口（天）。溢出条目顺延补发的上限——
# 超过窗口仍未送达的条目不再自动补发（避免很久之前的积压突然涌入）。
DEFAULT_LOOKBACK_DAYS = 7


def _notify_cfg() -> dict:
    """notify.yaml 配置（缺省容忍），仅供选片窗口等可选项。"""
    try:
        return load_notify_config()
    except Exception:
        return {}


def _now() -> str:
    import datetime
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ro_conn(db_path) -> sqlite3.Connection:
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _db_path(cfg: dict):
    """政策库路径：notify.yaml db_path 或默认 policies_live.db（POLICY_DB_PATH优先）。"""
    import os
    default = ROOT / "data" / "policies_live.db"
    return Path(os.environ.get("POLICY_DB_PATH") or cfg.get("db_path") or default)


def load_notify_config() -> dict:
    cfg = {}
    path = ROOT / "config" / "notify.yaml"
    if path.exists():
        try:
            import yaml
            cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001 - 配置坏了用默认值
            cfg = {}
    return cfg


# ============================================================ 通知状态库
class NotificationState:
    """独立通知状态库（与政策库完全分离）。"""

    def __init__(self, db_path=None):
        self.path = Path(db_path) if db_path else STATE_DB_DEFAULT
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS notification_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_id TEXT NOT NULL,
                notification_kind TEXT NOT NULL,
                policy_id INTEGER NOT NULL DEFAULT 0,
                content_fingerprint TEXT NOT NULL,
                send_status TEXT NOT NULL DEFAULT 'pending',
                first_attempt_at TEXT,
                last_attempt_at TEXT,
                sent_at TEXT,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                message_id TEXT,
                UNIQUE(target_id, notification_kind, policy_id, content_fingerprint)
            )""")
        self.conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_nl_status
            ON notification_log(send_status, target_id)""")
        self.conn.commit()

    def close(self):
        self.conn.close()

    def _find(self, target_id: str, kind: str, policy_id: int, fp: str):
        return self.conn.execute(
            "SELECT * FROM notification_log WHERE target_id=? AND notification_kind=? "
            "AND policy_id=? AND content_fingerprint=?",
            (target_id, kind, policy_id, fp)).fetchone()

    def already_sent(self, target_id: str, kind: str, policy_id: int, fp: str,
                     statuses: tuple = ("sent",)) -> bool:
        """statuses 指定视为已发送的状态集合：真实发送只认 'sent'；
        mock 运行只认 'mock'（mock记账绝不阻断后续真实发送）。"""
        row = self._find(target_id, kind, policy_id, fp)
        return bool(row and row["send_status"] in statuses)

    def record_attempt(self, target_id: str, kind: str, policy_id: int, fp: str) -> int:
        row = self._find(target_id, kind, policy_id, fp)
        now = _now()
        if row:
            # 已成功发送(sent)的记录绝不降级重试；mock也不覆盖真实记账
            if row["send_status"] == "sent":
                return row["id"]
            self.conn.execute(
                "UPDATE notification_log SET attempt_count=attempt_count+1, "
                "last_attempt_at=?, send_status='pending' WHERE id=?",
                (now, row["id"]))
            self.conn.commit()
            return row["id"]
        cur = self.conn.execute(
            "INSERT INTO notification_log(target_id, notification_kind, policy_id, "
            "content_fingerprint, send_status, first_attempt_at, last_attempt_at, "
            "attempt_count) VALUES(?,?,?,?, 'pending', ?, ?, 1)",
            (target_id, kind, policy_id, fp, now, now))
        self.conn.commit()
        return cur.lastrowid

    def record_sent(self, log_id: int, message_id: str, mock: bool = False):
        self.conn.execute(
            "UPDATE notification_log SET send_status=?, sent_at=?, message_id=?, "
            "last_error=NULL WHERE id=?",
            ("mock" if mock else "sent", _now(), message_id, log_id))
        self.conn.commit()

    def record_failed(self, log_id: int, error: str):
        self.conn.execute(
            "UPDATE notification_log SET send_status='failed', last_error=? WHERE id=?",
            (str(error)[:500], log_id))
        self.conn.commit()

    def stats(self) -> dict:
        rows = self.conn.execute(
            "SELECT send_status, COUNT(*) n FROM notification_log GROUP BY 1").fetchall()
        return {r["send_status"]: r["n"] for r in rows}

    def reset_mock(self):
        """清除mock记账（防止测试数据干扰）。"""
        self.conn.execute("DELETE FROM notification_log WHERE send_status='mock'")
        self.conn.commit()


# ============================================================ 选片
def _safe_url(url) -> str:
    u = str(url or "").strip()
    return u if u.lower().startswith(("http://", "https://")) else ""


def _domain_names() -> dict:
    from src.build_policy_site import load_domain_names
    return load_domain_names()


def _policy_items(conn, date: str, kinds: str, domain_names: dict) -> list:
    """按首次发现日期取政策条目并渲染为卡片item。kinds: 'ab' / 'pending'。

    残留缺口R1整改：选片窗口从"恰好等于当天"改为"≤ 发送日"——
    卡片容量溢出而未记账的条目，下次发送（下期简报）自然滚入，
    兑现"顺延至下期简报推送"的文案承诺。已发送条目由指纹记账
    在 plan_cards 层过滤，不依赖日期窗口。
    """
    if kinds == "ab":
        status_filter = "p.processing_status='included' AND p.relevance IN ('A','B')"
    else:
        status_filter = ("p.processing_status NOT IN ('included','excluded',"
                         "'duplicate_merged')")
    # 窗口=≤date；为了高效过滤仅取发送日前 DEFAULT_LOOKBACK_DAYS 天
    lookback = int(_notify_cfg().get("lookback_days", DEFAULT_LOOKBACK_DAYS))
    since = (datetime.date.fromisoformat(date) -
             datetime.timedelta(days=lookback - 1)).isoformat()
    win = "date(p.first_seen_at) BETWEEN ? AND ?"
    rows = conn.execute(
        f"""
        SELECT p.policy_id, p.title, p.document_number, p.region_id, p.published_at,
               p.relevance, p.summary, p.official_summary, p.classification_reason,
               p.classification_json, p.primary_domain, p.content_completeness,
               p.needs_review, p.last_error, p.canonical_url, p.issuer_names,
               p.processing_status, p.first_seen_at,
               r.region_name, r.administrative_level
        FROM policies p JOIN regions r ON r.region_id = p.region_id
        WHERE {win} AND {status_filter}
        ORDER BY p.published_at DESC, p.policy_id DESC
        """, (since, date)).fetchall()
    if not rows:
        return []

    dom_map, tag_map = {}, {}
    for d in conn.execute(
            "SELECT pd.policy_id, pd.domain_id FROM policy_domains pd "
            "JOIN policies p ON p.policy_id=pd.policy_id WHERE " + win, (since, date)):
        dom_map.setdefault(d["policy_id"], []).append(d["domain_id"])
    for t in conn.execute(
            "SELECT pt.policy_id, g.tag_name FROM policy_tags pt JOIN tags g "
            "ON g.tag_id=pt.tag_id JOIN policies p ON p.policy_id=pt.policy_id "
            "WHERE " + win, (since, date)):
        tag_map.setdefault(t["policy_id"], []).append(t["tag_name"])
    dept_map = {}
    for d in conn.execute(
            "SELECT pd.policy_id, dep.department_name FROM policy_departments pd "
            "JOIN departments dep ON dep.department_id=pd.department_id "
            "JOIN policies p ON p.policy_id=pd.policy_id WHERE " + win,
            (since, date)):
        dept_map.setdefault(d["policy_id"], []).append(d["department_name"])
    psrc_map = {}
    for s in conn.execute(
            "SELECT ps.policy_id, ps.discovered_url, ps.is_canonical FROM policy_sources ps "
            "JOIN policies p ON p.policy_id=ps.policy_id WHERE " + win + " "
            "ORDER BY ps.is_canonical DESC", (since, date)):
        psrc_map.setdefault(s["policy_id"], []).append(s["discovered_url"])
    screen_map = {}
    for s in conn.execute(
            "SELECT policy_id, screen_result, screen_reason FROM discovered_items "
            "WHERE policy_id IN (SELECT policy_id FROM policies WHERE "
            "date(first_seen_at) BETWEEN ? AND ?)", (since, date)):
        cur = screen_map.get(s["policy_id"])
        if cur is None or s["screen_result"] == "candidate":
            screen_map[s["policy_id"]] = (s["screen_result"], s["screen_reason"])

    items = []
    for row in rows:
        clf = {}
        try:
            v = json.loads(row["classification_json"]) if row["classification_json"] else None
            if isinstance(v, dict):
                clf = v
        except ValueError:
            clf = {}
        issuers = dept_map.get(row["policy_id"]) or []
        if not issuers:
            try:
                v = json.loads(row["issuer_names"]) if row["issuer_names"] else []
                if isinstance(v, list):
                    issuers = [str(x) for x in v if str(x).strip()]
            except ValueError:
                issuers = []
        domains = [domain_names.get(d, d) for d in dom_map.get(row["policy_id"], [])]
        if not domains and row["primary_domain"]:
            domains = [domain_names.get(row["primary_domain"], row["primary_domain"])]
        url = _safe_url(row["canonical_url"])
        if not url:
            for u in psrc_map.get(row["policy_id"], []):
                url = _safe_url(u)
                if url:
                    break
        if row["processing_status"] == "included" and row["relevance"] == "A":
            level = "high"
        elif row["processing_status"] == "included" and row["relevance"] == "B":
            level = "medium"
        else:
            level = "pending"
        comp = row["content_completeness"] or "unknown"
        comp_label = {
            "complete": "正文完整", "partial": "正文部分提取", "summary_only": "仅摘要",
            "attachment_failed": "附件提取失败", "needs_ocr": "需OCR",
            "text_truncated": "正文截断", "incomplete": "正文不完整",
            "unknown": "完整性未知"}.get(comp, comp)
        reason = (clf.get("reason") or row["classification_reason"] or "").strip()
        screen = screen_map.get(row["policy_id"], (None, ""))
        if not reason and level == "pending":
            reason = (screen[1] or row["last_error"] or "").strip()
        items.append({
            "id": row["policy_id"],
            "title": row["title"],
            "region_name": row["region_name"],
            "issuers": issuers[:3],
            # _first_seen：当日新增统计用（R1），不进指纹/卡片渲染
            "_first_seen": str(row["first_seen_at"] or "")[:10],
            "published_at": str(row["published_at"] or "")[:10],
            "level": level,
            "relevance": row["relevance"],
            "reason": reason,
            "summary": (clf.get("summary") or row["summary"] or
                        row["official_summary"] or "").strip()[:200],
            "evidence": [str(e) for e in (clf.get("evidence") or [])][:2],
            "domains": domains[:4],
            "tags": tag_map.get(row["policy_id"], [])[:6],
            "completeness": comp,
            "completeness_label": comp_label,
            "official_url": url,
            "screen_result": screen[0],
        })
    # pending候选排序：初筛candidate优先于uncertain
    if kinds == "pending":
        items.sort(key=lambda x: (x["screen_result"] != "candidate",
                                  x["published_at"] or "", -x["id"]))
    return items


def item_fingerprint(item: dict) -> str:
    """内容指纹：通知相关的稳定字段。内容变更→指纹变化→允许再次通知。"""
    basis = json.dumps({
        "id": item.get("id"),
        "title": item.get("title"),
        "level": item.get("level"),
        "reason": item.get("reason"),
        "evidence": item.get("evidence"),
        "domains": item.get("domains"),
        "published_at": item.get("published_at"),
        "official_url": item.get("official_url"),
        "completeness": item.get("completeness"),
    }, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def select_daily(conn, date: str) -> dict:
    """取发送日的全部通知素材（只读政策库）。

    R1整改：ab/pending 均取回看窗口（默认7天）内、发送日为止的
    全部条目；"当日新增"统计（summary.new_a/new_b）仍按date当天
    计算，与卡片副标题口径一致。
    """
    domain_names = _domain_names()
    ab = _policy_items(conn, date, "ab", domain_names)
    pending = _policy_items(conn, date, "pending", domain_names)
    items_a = [x for x in ab if x["level"] == "high"]
    items_b = [x for x in ab if x["level"] == "medium"]
    # 当日新增（副标题口径）：仅date当天首见的A/B
    day_a = [x for x in items_a if str(x.get("_first_seen", ""))[:10] == date]
    day_b = [x for x in items_b if str(x.get("_first_seen", ""))[:10] == date]

    batch = conn.execute(
        "SELECT batch_id, started_at, finished_at, status, trigger FROM crawl_batches "
        "WHERE date(started_at)=? ORDER BY batch_id DESC LIMIT 1", (date,)).fetchone()
    failures, zero_sources = [], []
    if batch:
        for lg in conn.execute(
                "SELECT l.*, s.column_name, s.source_key FROM crawl_logs l "
                "LEFT JOIN sources s ON s.source_id=l.source_id "
                "WHERE l.batch_id=? ORDER BY l.log_id", (batch["batch_id"],)):
            reason = (lg["failure_reason"] or "").strip()
            anomaly = (lg["anomaly"] or "").strip()
            if reason or anomaly or (lg["failed"] or 0) > 0:
                failures.append({
                    "source_key": lg["source_key"] or f"source-{lg['source_id']}",
                    "column": lg["column_name"] or "",
                    "reason": reason[:200] or anomaly[:200]})
            elif (lg["items_found"] or 0) == 0:
                zero_sources.append({
                    "source_key": lg["source_key"] or f"source-{lg['source_id']}",
                    "column": lg["column_name"] or ""})

    generated = conn.execute("SELECT MAX(updated_at) FROM policies").fetchone()[0] or ""
    need_human = conn.execute(
        "SELECT COUNT(*) FROM policies WHERE needs_review=1 AND processing_status "
        "NOT IN ('excluded','duplicate_merged')").fetchone()[0]
    summary = {
        "date": date,
        "generated_at": str(generated)[:19],
        "new_a": len(day_a),
        "new_b": len(day_b),
        "new_pending": len(pending),
        "failed_sources": len(failures),
        "need_human": need_human,
    }
    return {"items_a": items_a, "items_b": items_b, "items_pending": pending,
            "failures": failures, "zero_sources": zero_sources,
            "batch_info": dict(batch) if batch else None, "summary": summary}


def anomaly_fingerprint(batch_info: dict, failures: list, zero_sources: list) -> str:
    basis = json.dumps({
        "batch_id": (batch_info or {}).get("batch_id"),
        "failures": [(f["source_key"], f["reason"]) for f in failures],
        "zero": sorted(z["source_key"] for z in zero_sources),
    }, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


# ============================================================ 卡片组装（含去重）
@dataclass
class PlannedCard:
    kind: str
    card: dict
    policy_items: list = field(default_factory=list)
    fingerprint: str = ""
    is_batch: bool = False
    # 实际计入通知记账的条目（含指纹去重）。默认与展示条目一致；
    # digest卡片容量有限时，溢出条目不在卡片中展示、也不记账，
    # 下次发送时重新进入选片（修复"溢出即丢失"——曾把未展示条目
    # 记为已发送导致其永远收不到推送）。
    accounted_items: list = None

    def __post_init__(self):
        if self.accounted_items is None:
            self.accounted_items = self.policy_items

    def describe(self) -> str:
        n = len(self.policy_items) if not self.is_batch else "-"
        acc = "" if (self.is_batch or
                     len(self.accounted_items) == len(self.policy_items)) \
            else f"(记账{len(self.accounted_items)})"
        return f"kind={self.kind} items={n}{acc} fp={self.fingerprint}"


def plan_cards(conn, date: str, target_id: str, state: NotificationState,
               site_base_url: str = "", limits: dict = None,
               sent_statuses: tuple = ("sent",)):
    """v2：普通日报只规划一张A/B合并digest卡片。

    - 待确认候选与采集异常不进入普通日报（数据保留在库与前端数据状态页）；
    - 卡片头部A/B数量基于本次未发送的正式A/B项（增量推送时标题与内容一致）；
    - 已成功发送的政策不重复推送；新政策稍后进入A/B仍可增量送达；
    - A/B都无未发送项时不生成卡片。
    返回 (planned, daily_data)。sent_statuses 区分真实/mock 记账。
    """
    data = select_daily(conn, date)
    planned = []

    def _sent(kind, policy_id, fp):
        return state.already_sent(target_id, kind, policy_id, fp,
                                  statuses=sent_statuses)

    unsent_a = [it for it in data["items_a"]
                if not _sent(KIND_DIGEST, it["id"], item_fingerprint(it))]
    unsent_b = [it for it in data["items_b"]
                if not _sent(KIND_DIGEST, it["id"], item_fingerprint(it))]
    if not unsent_a and not unsent_b:
        return planned, data

    card = card_builder.build_daily_digest(
        unsent_a, unsent_b,
        generated_at=data["summary"].get("generated_at", ""),
        site_base_url=site_base_url, limits=limits)
    if card is None:
        return planned, data
    # 只对卡片实际展示的条目记账：卡片容量有限（默认5条），
    # 溢出条目不写sent——下次发送时它们仍是"未发送"，会重新
    # 进入卡片补发，而不是被指纹去重永久跳过。
    slots = card_builder.allocate_slots(unsent_a, unsent_b, limits)
    shown = (unsent_a[: slots["a_take"]] + unsent_b[: slots["b_take"]])
    planned.append(PlannedCard(
        kind=KIND_DIGEST, card=card,
        policy_items=unsent_a + unsent_b,
        accounted_items=shown))
    return planned, data


# ============================================================ 发送
def send_daily(conn, date: str, settings_obj, *, mock: bool,
               target_filter: str = "", state: NotificationState = None,
               site_base_url: str = "", limits: dict = None) -> int:
    """按目标逐一规划（每目标独立去重）并发送。返回退出码。

    真实发送时 site_base_url 必须为合法 http(s) 地址（卡片唯一前端主入口），
    为空/非法直接报错停止，避免发出缺少入口的不完整卡片；mock/dry-run 放行。
    """
    import requests

    base = str(site_base_url or "").strip().rstrip("/")
    if not mock and not base:
        print("[notify] 真实发送被拒绝：config/notify.yaml 的 site_base_url 为空。"
              "请配置飞书用户可访问的简报地址（http/https）后重试。", flush=True)
        return 2
    if base and not str(base).lower().startswith(("http://", "https://")):
        if not mock:
            print(f"[notify] 真实发送被拒绝：site_base_url 非法（{base[:40]}…）。",
                  flush=True)
            return 2
        base = ""

    targets = [t for t in settings_obj.targets
               if not target_filter or t.id == target_filter]
    if not targets:
        print(f"[notify] 没有匹配的目标（filter={target_filter}）", flush=True)
        return 2

    transport = MockTransport() if mock else requests.Session()
    sent_statuses = ("mock",) if mock else ("sent",)
    exit_code = 0
    for target in targets:
        try:
            planned, data = plan_cards(conn, date, target.id, state,
                                       site_base_url=base, limits=limits,
                                       sent_statuses=sent_statuses)
        except Exception as e:  # noqa: BLE001 - 选片失败不影响其他目标
            print(f"[{target.id}] 选片失败: {type(e).__name__}: {e}", flush=True)
            exit_code = 1
            continue
        if not planned:
            print(f"[{target.id}] {date} 无待发内容（已发送过或当日无数据）", flush=True)
            continue
        token = None
        for pc in planned:
            if not mock and token is None:
                try:
                    token = fetch_tenant_token(transport, settings_obj.app_id,
                                               settings_obj.app_secret)
                except FeishuError as e:
                    print(f"[{target.id}] 获取token失败: {e}", flush=True)
                    exit_code = 1
                    break
            log_ids = []
            if state is not None:
                # 记账范围=卡片实际展示条目（accounted_items）；
                # 溢出条目不记账，下次发送重新进入选片补发。
                for it in (pc.accounted_items
                           if not pc.is_batch else pc.policy_items):
                    log_ids.append(state.record_attempt(
                        target.id, pc.kind, it["id"], item_fingerprint(it)))
                if pc.is_batch:
                    log_ids.append(state.record_attempt(
                        target.id, pc.kind, BATCH_POLICY_ID, pc.fingerprint))
            try:
                if mock:
                    resp_message_id = f"mock_{pc.kind}_{target.id}"
                else:
                    resp = send_message(transport, token, target.receive_id_type,
                                        target.receive_id,
                                        card_builder.encode_content(pc.card))
                    resp_message_id = resp.message_id
                if state is not None:
                    for lid in log_ids:
                        state.record_sent(lid, resp_message_id, mock=mock)
                print(f"[{target.id}] 已发送 {pc.kind} "
                      f"(message_id={resp_message_id}, 条目={len(pc.policy_items)})",
                      flush=True)
            except FeishuError as e:
                if state is not None:
                    for lid in log_ids:
                        state.record_failed(lid, str(e))
                print(f"[{target.id}] 发送失败 {pc.kind}: {e}", flush=True)
                exit_code = 1
                # 单卡失败不中断该目标其余卡片，单目标失败不影响其他目标
    return exit_code
