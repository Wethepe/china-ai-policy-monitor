# -*- coding: utf-8 -*-
"""政策监控飞书卡片构造（CardKit 2.0，本项目独立实现）。

v2 重构（单卡AB合并日报）：
- 普通日报只生成一张"AI产业政策简报"卡片（A/B两分区），不再分4张；
- 待确认候选与采集异常不进入普通日报（构造函数保留供内部调试，日报流程不调用）；
- 单条政策：标题 → 地区·日期 → 领域短名标签（≤3+N）→ 单段原文依据（100-150字）
  → "官方原文 →"文本链接；不展示机关/摘要/reason/完整性/技术状态；
- 底部唯一主按钮"打开AI产业政策简报"（site_base_url/#/），下带低权重更新时间；
- 容量：A≤3+B≤2，总数≤5，不足名额可互补；溢出显示"另有N条正式收录政策"。

标签语法：飞书CardKit markdown支持 <text_tag color='...'>（参考项目已在真实
客户端验证），本地预览器同步渲染该标记，绝不把源码显示给读者。
证据纪律：仅渲染item.evidence真实内容，缺失明示"原文依据暂未提取"，不生成。
"""
from __future__ import annotations

import json
import re
from typing import Optional

HEADER_TEMPLATE_BLUE = "blue"
HEADER_TEMPLATE_GREY = "grey"

# 领域短名映射（卡片专用，4-6字）
DOMAIN_SHORT_NAMES = {
    "技术研发与创新支持": "技术研发",
    "算力与基础设施": "算力基建",
    "科技金融与产业支持": "科技金融",
    "数据资源与AI安全治理": "数据治理",
    "数据与安全治理": "数据治理",
    "AI+应用与技术扩散": "AI+应用",
    "AI+行业应用": "AI+应用",
}

# 短名→CardKit text_tag色名（低饱和集合，参考项目客户端验证过的取值）
_TAG_COLOR = {
    "技术研发": "blue", "算力基建": "purple", "科技金融": "green",
    "数据治理": "yellow", "AI+应用": "turquoise", "其他": "grey",
}

DEFAULT_LIMITS = {"total": 5, "preferred_a": 3, "preferred_b": 2}
MAX_TITLE_CHARS = 80
EVIDENCE_MAX = 150


def _plain_text(content: str) -> dict:
    return {"tag": "plain_text", "content": content}


def _markdown(content: str, **kw) -> dict:
    el = {"tag": "markdown", "content": content}
    if kw.get("text_size"):
        el["text_size"] = kw["text_size"]
    return el


def encode_content(card: dict) -> str:
    return json.dumps(card, ensure_ascii=False)


def _safe_url(url) -> str:
    u = str(url or "").strip()
    return u if u.lower().startswith(("http://", "https://")) else ""


def _clip(text, limit: int) -> str:
    t = " ".join(str(text or "").split())
    if len(t) <= limit:
        return t
    return t[: limit - 1].rstrip() + "…"


def domain_tag(name: str) -> str:
    """领域名→CardKit text_tag（短名+低饱和色块）。"""
    short = DOMAIN_SHORT_NAMES.get(str(name or "").strip(), "其他")
    return f"<text_tag color='{_TAG_COLOR.get(short, 'grey')}'>{short}</text_tag>"


def _md_escape(text) -> str:
    """转义markdown特殊字符（防注入；text_tag由本模块生成不受影响）。"""
    s = str(text or "")
    for ch in ("\\", "`", "*", "_", "~", "[", "]"):
        s = s.replace(ch, "\\" + ch)
    return s


# ---------------------------------------------------------------- 单条政策
def _policy_section(item: dict) -> list:
    """单条政策：标题 → 地区·日期 → 领域标签行 → 原文依据 → 官方原文链接。

    视觉（参考ZAI-Paper客户端验证写法）：标题用品牌蓝粗体font、meta灰notation、
    证据放collapsible_panel（默认展开一行引导改为默认收起、浅灰圆角面板）、
    官方原文为小号描边按钮（column_set并排）。
    """
    els = []

    # 1. 标题（品牌蓝粗体，截断80字，无等级后缀）
    title = _clip(item.get("title"), MAX_TITLE_CHARS)
    els.append(_markdown(f"**<font color='blue'>{_md_escape(title)}</font>**"))

    # 2. 地区 · 发布日期（灰色notation；缺失如实标注，不编造）
    region = str(item.get("region_name") or "").strip()
    pub = str(item.get("published_at") or "").strip()
    if region and pub:
        meta = region + " · " + pub
    elif region:
        meta = region + " · 发布日期未知"
    elif pub:
        meta = pub
    else:
        meta = "发布日期未知"
    els.append(_markdown(f"<font color='grey'>{_md_escape(meta)}</font>",
                         text_size="notation"))

    # 3. 领域标签独占一行（≤3个短名标签，超出+N弱灰）
    domains = [str(d) for d in (item.get("domains") or []) if str(d).strip()]
    tags = " ".join(domain_tag(d) for d in domains[:3])
    if len(domains) > 3:
        tags += f" <text_tag color='grey'>+{len(domains) - 3}</text_tag>"
    if tags:
        els.append(_markdown(tags))

    # 4. 政策原文依据：collapsible_panel（浅灰圆角面板，默认收起；
    #    仅真实evidence第一条有效项，截断150字；缺失明示不编造）
    ev = _clip(next((e for e in (item.get("evidence") or []) if str(e).strip()), ""),
               EVIDENCE_MAX)
    if ev:
        els.append({
            "tag": "collapsible_panel",
            "border": {"color": "grey", "corner_radius": "6px"},
            "expanded": False,
            "header": {
                "padding": "4px", "position": "top", "width": "fill",
                "title": {"content": "政策原文依据", "tag": "plain_text"},
            },
            "margin": "6px 0px 0px 0px", "padding": "8px",
            "elements": [{
                "tag": "div", "margin": "0px", "width": "fill",
                "text": {"content": ev, "tag": "plain_text",
                         "text_align": "left", "text_color": "default",
                         "text_size": "notation"},
            }],
        })
    else:
        els.append(_markdown("<font color='grey'>原文依据暂未提取</font>",
                             text_size="notation"))

    # 5. 官方原文：小号描边按钮（auto宽度不拉伸；非法URL降级为灰字提示）
    url = _safe_url(item.get("official_url"))
    if url:
        els.append({
            "tag": "column_set", "flex_mode": "none",
            "horizontal_spacing": "8px", "margin": "4px 0px 0px 0px",
            "columns": [{
                "tag": "column", "width": "auto",
                "elements": [{
                    "tag": "button",
                    "text": {"content": "官方原文", "tag": "plain_text"},
                    "type": "default", "size": "small", "width": "default",
                    "margin": "4px 0px 4px 0px",
                    "behaviors": [{"type": "open_url", "default_url": url}],
                }],
            }],
        })
    else:
        els.append(_markdown("<font color='grey'>官方原文链接暂不可用</font>",
                             text_size="notation"))

    return els


# ---------------------------------------------------------------- 容量分配
def allocate_slots(items_a: list, items_b: list, limits: dict) -> dict:
    """A≤preferred_a、B≤preferred_b、总≤total；不足名额互补给另一类。"""
    lim = {**DEFAULT_LIMITS, **(limits or {})}
    total = int(lim.get("total", 5))
    pa = int(lim.get("preferred_a", 3))
    pb = int(lim.get("preferred_b", 2))
    na = min(len(items_a), pa)
    nb = min(len(items_b), pb)
    if na < pa and len(items_b) > nb and na + nb < total:
        nb = min(len(items_b), nb + (pa - na), total - na)
    if nb < pb and len(items_a) > na and na + nb < total:
        na = min(len(items_a), na + (pb - nb), total - nb)
    return {"a_take": na, "b_take": nb}


# ---------------------------------------------------------------- 主卡片
def build_daily_digest(items_a: list, items_b: list, *, generated_at: str = "",
                       site_base_url: str = "",
                       limits: dict = None) -> Optional[dict]:
    """构造单张"AI产业政策简报"卡片（A/B合并）。

    - items_a/items_b：本次卡片涉及的正式A/B政策（传入未发送项，标题数量与其一致）；
    - A/B都为空返回None（不发送普通日报）；
    - site_base_url：前端地址（渲染为{base}/#/主按钮），空则不渲染按钮
      （真实发送侧必须校验非空，避免发不完整卡片）。
    """
    if not items_a and not items_b:
        return None
    slots = allocate_slots(items_a, items_b, limits)
    a_show = items_a[: slots["a_take"]]
    b_show = items_b[: slots["b_take"]]
    overflow = (len(items_a) - slots["a_take"]) + (len(items_b) - slots["b_take"])

    # 头部副标题（R1对齐）：区分"今日新增"（首见=发送日）与
    # "含补发"（往日溢出顺延条目）。条目未携带_first_seen时
    # （旧调用方/手工构造）保持旧行为：全部按今日新增口径。
    m_day = re.match(r"(\d{4}-\d{2}-\d{2})", str(generated_at or ""))
    send_day = m_day.group(1) if m_day else ""
    has_fs = any(str(it.get("_first_seen") or "") for it in items_a + items_b)

    def _is_today(it):
        if not has_fs:
            return True   # 无首见信息：不区分，保持旧口径
        return bool(send_day) and str(it.get("_first_seen") or "")[:10] == send_day

    day_a = [x for x in items_a if _is_today(x)]
    day_b = [x for x in items_b if _is_today(x)]
    carry = (len(items_a) - len(day_a)) + (len(items_b) - len(day_b))
    parts = []
    if day_a:
        parts.append(f"A类 {len(day_a)}条")
    if day_b:
        parts.append(f"B类 {len(day_b)}条")
    if parts:
        subtitle = "今日新增：" + " · ".join(parts)
        if carry > 0:
            subtitle += f"（含顺延补发 {carry} 条）"
    else:
        # 全部为顺延补发（发送日无新增）
        subtitle = f"顺延补发往期政策 {carry} 条"

    # 日期：MM月DD日（来自generated_at）
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(generated_at or ""))
    day_txt = f"{int(m.group(2))}月{int(m.group(3))}日" if m else ""

    els = []
    # ---- A类分区（品牌蓝标识+蓝色计数） ----
    if a_show:
        els.append(_markdown(
            f"**<text_tag color='blue'>A类｜直接相关</text_tag>**"
            f"<font color='blue'>  {len(items_a)}条</font>"))
        for i, item in enumerate(a_show):
            if i:
                els.append({"tag": "hr", "margin": "0px"})
            els.extend(_policy_section(item))
    # ---- 区域间轻量分隔 ----
    if a_show and b_show:
        els.append({"tag": "hr"})
    # ---- B类分区（灰蓝低权重标识） ----
    if b_show:
        els.append(_markdown(
            f"**<text_tag color='grey'>B类｜重要关联</text_tag>**"
            f"<font color='grey'>  {len(items_b)}条</font>"))
        for i, item in enumerate(b_show):
            if i:
                els.append({"tag": "hr", "margin": "0px"})
            els.extend(_policy_section(item))
    # ---- 溢出提示（低权重，非橙色） ----
    # R1机制已兑现：溢出条目不记账，下期选片窗口（首见≤发送日）自然滚入
    if overflow > 0:
        els.append(_markdown(
            f"<font color='grey'>本期共 {len(items_a) + len(items_b)} 条，"
            f"其余 {overflow} 条将顺延至下期简报自动推送，无需操作。</font>",
            text_size="notation"))
    # ---- 底部唯一主按钮（primary_filled 全宽，ZAI-Paper验证写法） ----
    base = str(site_base_url or "").strip().rstrip("/")
    if base and _safe_url(base + "/"):
        els.append({
            "tag": "button",
            "element_id": "open_policy_brief",
            "text": {"content": "打开AI产业政策简报", "tag": "plain_text"},
            "type": "primary_filled",
            "size": "medium",
            "width": "fill",
            "margin": "6px 0px 4px 0px",
            "behaviors": [{"type": "open_url", "default_url": base + "/#/"}],
        })
    # ---- 更新时间（精确到分） ----
    ts = str(generated_at or "")[:16]
    if ts:
        els.append(_markdown(f"<font color='grey'>数据更新：{ts}</font>",
                             text_size="notation", align="center"))

    return {
        "schema": "2.0",
        # 注意：不放 config.update_multi——2026-12-10 实测该字段被当前
        # 租户/客户端以 300302(卡片内容校验失败,外层230099)拒绝，且本卡片
        # 无多人协作更新需求，删除后发送成功（见迁移诊断记录）。
        "header": {
            "template": HEADER_TEMPLATE_BLUE,
            "title": _plain_text(
                "AI产业政策简报" + (f" · {day_txt}" if day_txt else "")),
            "subtitle": _plain_text(subtitle),
        },
        "body": {"elements": els},
    }


# ------------------------------------------- 内部调试卡（不进入普通日报）
def build_anomaly_card(failures: list, zero_sources: list, batch_info: dict,
                       summary: dict, *, limit: int = 10,
                       site_base_url: str = "") -> dict:
    """运维异常摘要卡。保留供内部调试/未来运维专用通道；普通日报流程不调用。"""
    els = [_markdown("**采集失败来源**")]
    for f in (failures or [])[:limit]:
        els.append(_markdown(
            "- " + _md_escape(f.get("column") or f.get("source_key")) + "：" +
            _md_escape(_clip(f.get("reason") or f.get("anomaly"), 120))))
    if zero_sources:
        zs = "、".join(_md_escape(_clip(z.get("column") or z.get("source_key"), 40))
                       for z in zero_sources[:limit])
        els.append(_markdown("**零结果来源**（返回0条）"))
        els.append(_markdown(zs))
    if batch_info:
        els.append(_markdown(
            f"批次 #{batch_info.get('batch_id')} · " +
            _md_escape(str(batch_info.get("status"))), text_size="notation"))
    return {
        "schema": "2.0",
        "header": {
            "template": HEADER_TEMPLATE_GREY,
            "title": _plain_text("采集异常摘要（内部）"),
            "subtitle": _plain_text(str(summary.get("date", ""))),
        },
        "body": {"elements": els},
    }


def build_smoke_test_card() -> dict:
    return {
        "schema": "2.0",
        "header": {
            "template": HEADER_TEMPLATE_BLUE,
            "title": _plain_text("AI产业政策监控系统 · 冒烟测试"),
            "subtitle": _plain_text("如果你看到这张卡片，说明凭据与目标配置可用"),
        },
        "body": {"elements": [
            _markdown("这是冒烟测试卡片，不包含任何政策数据。"),
        ]},
    }
