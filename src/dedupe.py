# -*- coding: utf-8 -*-
"""分层去重（审计 P1-4）。

层1 canonical URL 精确；
层2 标准化文号 + 发文机关（文号相同但机关/地区冲突 => 人工复核，不自动合并）；
层3 标准化标题 + 发文机关 + 地区（不同地区同名不合并）；
层4 正文规范化指纹（容忍页眉/空白差异）；
层5 近似标题（同地区相似度>0.92）=> 疑似重复，仅标记 needs_review，不自动合并。

跨来源命中层1-4：不新建 duplicate 主体，向既有主体追加 policy_sources 并回链发现记录。
"""
import re
import sqlite3
from dataclasses import dataclass
from difflib import SequenceMatcher

from src import settings


@dataclass
class DuplicateMatch:
    policy_id: int
    layer: int                 # 1-4 自动合并层
    how: str
    conflict: bool = False     # True => 不自动合并，进入人工复核


def _issuer_key(issuers: list) -> str:
    """机关归一化键：取主机关，去地区常用前缀干扰仅做轻清理。"""
    if not issuers:
        return ""
    return re.sub(r"\s+", "", issuers[0]).lower()


def _norm_issuer_one(name: str) -> str:
    return re.sub(r"\s+", "", name or "").lower()


def find_duplicate(conn, *, url: str, title: str, region_id: str, doc_number: str,
                   issuers: list, content_hash: str) -> DuplicateMatch | None:
    """在既有政策中查找同一政策主体。返回None表示新政策。"""
    tn = settings.normalize_title(title)
    dn = settings.normalize_doc_number(doc_number)
    ik = _issuer_key(issuers)

    # 层1：canonical URL
    if url:
        row = conn.execute(
            "SELECT policy_id FROM policies WHERE canonical_url=? "
            "AND processing_status NOT IN ('dead_letter') LIMIT 1", (url,)).fetchone()
        if row:
            return DuplicateMatch(row[0], 1, "canonical_url")

    # 层2：文号 + 发文机关
    # 第三轮#2整改：document_number_norm 影子列等值索引（v7迁移+触发器维护）。
    # 查询集=归一化同文号的所有行——原文等值与格式变体（全角〔〕vs半角[]、
    # 空白差异）统一命中，无任何LIMIT窗口，库任意大小时同文号都能比对。
    # Python侧normalize_doc_number精确复核兜底（影子列SQL归一化是近似）。
    if dn:
        import json as _json
        # 防御：未经init_db迁移的手工连接可能缺影子列——降级为
        # 原文等值（v6索引仍可用）；正常路径（init_db）总有该列
        try:
            rows = conn.execute(
                "SELECT policy_id, document_number, region_id, issuer_names FROM policies "
                "WHERE document_number_norm = ? AND processing_status "
                "NOT IN ('dead_letter') ORDER BY policy_id DESC", (dn,)).fetchall()
        except sqlite3.OperationalError:
            rows = conn.execute(
                "SELECT policy_id, document_number, region_id, issuer_names FROM policies "
                "WHERE document_number = ? AND processing_status "
                "NOT IN ('dead_letter') ORDER BY policy_id DESC",
                (doc_number or None,)).fetchall()
        for r in rows:
            if settings.normalize_doc_number(r["document_number"]) != dn:
                continue    # 影子列近似召回，Python精确复核排除
            try:
                old_issuers = _json.loads(r["issuer_names"] or "[]")
            except Exception:
                old_issuers = []
            old_ik = _issuer_key(old_issuers)
            if ik and old_ik and _norm_issuer_one(old_ik) != _norm_issuer_one(ik):
                return DuplicateMatch(r["policy_id"], 2, "doc_number_conflict", conflict=True)
            if r["region_id"] != region_id:
                # 同文号跨地区（转发/误录）=> 冲突复核
                return DuplicateMatch(r["policy_id"], 2, "doc_number_region_conflict",
                                      conflict=True)
            return DuplicateMatch(r["policy_id"], 2, "doc_number+issuer")

    # 层3：标题 + 地区（仅当双方都无文号可比时；同题不同文号=两份文件不合并）
    if tn and not dn:
        rows = conn.execute(
            "SELECT policy_id, document_number FROM policies WHERE title_norm=? AND region_id=? "
            "AND processing_status NOT IN ('dead_letter') LIMIT 5", (tn, region_id)).fetchall()
        for row in rows:
            old_dn = row["document_number"]
            if old_dn and settings.normalize_doc_number(old_dn):
                continue  # 既有文号但新文件没有文号信息：保守起见不合并，进层4/5
            return DuplicateMatch(row[0], 3, f"title+region[{region_id}]")

    # 层4：正文规范化指纹
    if content_hash:
        row = conn.execute(
            "SELECT policy_id FROM policies WHERE content_hash=? AND content_hash!='' "
            "AND processing_status NOT IN ('dead_letter') LIMIT 1", (content_hash,)).fetchone()
        if row:
            return DuplicateMatch(row[0], 4, "content_fingerprint")

    # 层5：近似标题（同地区）——只标记疑似，不合并
    # 对抗审查P2-7：同上，ORDER BY policy_id DESC 保证新政策优先比对
    if tn:
        rows = conn.execute(
            "SELECT policy_id, title_norm FROM policies WHERE region_id=? "
            "AND processing_status NOT IN ('dead_letter') "
            "ORDER BY policy_id DESC LIMIT 500", (region_id,)).fetchall()
        for r in rows:
            other = r["title_norm"] or ""
            if not other or other == tn:
                continue
            if SequenceMatcher(None, tn, other).ratio() > 0.92:
                return DuplicateMatch(r["policy_id"], 5, "suspected_similar_title",
                                      conflict=True)
    return None


def merge_source_into_policy(conn, policy_id: int, source_id: int, url: str,
                             discovered_at: str) -> None:
    """同一政策被另一官方来源发现：只追加来源关联，不建新主体（审计 P1-4 要求7）。"""
    conn.execute(
        "INSERT OR IGNORE INTO policy_sources(policy_id, source_id, discovered_url, "
        "discovered_at, is_canonical) VALUES(?,?,?,?,0)",
        (policy_id, source_id, url, discovered_at))
    conn.execute("UPDATE policies SET last_checked_at=? WHERE policy_id=?",
                 (discovered_at, policy_id))
