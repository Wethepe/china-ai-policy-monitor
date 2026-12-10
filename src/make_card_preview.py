# -*- coding: utf-8 -*-
"""生成本地飞书卡片预览页 data/policy_site/card-preview.html。

- 使用真实的 plan_cards 输出（dry-run同路径），不手写假预览；
- v2：普通日报只有一张A/B合并digest卡（无pending/anomaly卡）；
- 预览器同步渲染CardKit标记：<text_tag color='..'>、markdown粗体/引用/链接/
  notation小字，绝不显示原始标签源码；
- 全程不联网、不记账、不发送。
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import html as H

from src import notify_policy
from src.feishu import cards as card_builder
from src.notify_policy import NotificationState, plan_cards, _ro_conn

OUT = ROOT / "data" / "policy_site" / "card-preview.html"

TPL_HEAD = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>飞书卡片预览 · AI产业政策简报</title>
<style>
body{background:#EDEFF2;font-family:"Segoe UI","Microsoft YaHei",sans-serif;
     padding:24px;display:flex;flex-direction:column;align-items:center;gap:20px;margin:0}
.frame{width:520px;background:#fff;border-radius:12px;overflow:hidden;
  box-shadow:0 2px 10px rgba(0,0,0,.09)}
.h{padding:16px 20px;color:#fff;background:#3379FF}
.h .t{font-size:17px;font-weight:700}
.h .s{font-size:13px;opacity:.92;margin-top:3px}
.b{padding:10px 20px 16px;font-size:14px;color:#1F2329;line-height:1.65}
.hr{border:none;border-top:1px solid #F0F1F3;margin:10px 0}
.md{margin:6px 0}
.md.b{font-size:15px;font-weight:700;line-height:1.5}
.meta{color:#646A73;font-size:13px;margin:2px 0 4px}
.tags{margin:2px 0 6px;display:flex;gap:6px;flex-wrap:wrap}
.tt{display:inline-flex;align-items:center;height:23px;padding:0 8px;
    border-radius:5px;font-size:11.5px;font-weight:500}
.tt-blue{background:#E1EFFF;color:#1554CB}
.tt-purple{background:#EFDDFF;color:#6B2FBB}
.tt-green{background:#D7F1E1;color:#0A7C4A}
.tt-yellow{background:#FFF0D9;color:#B25E00}
.tt-turquoise{background:#D8F4F5;color:#0F878C}
.tt-grey{background:#F0F1F3;color:#646A73}
.ev{border-left:3px solid #C9CFD6;background:#F7F8FA;padding:8px 12px;
    margin:6px 0;font-size:13px;color:#3A4149;border-radius:0 6px 6px 0;line-height:1.7}
.link{color:#1554CB;font-size:13.5px;text-decoration:none;font-weight:500}
.link:hover{text-decoration:underline}
.notation{color:#8F959E;font-size:11.5px;margin:2px 0}
.panel{border:1px solid #E5E7EB;border-radius:6px;margin:6px 0;background:#FAFBFC}
.panel summary{cursor:pointer;padding:5px 10px;font-size:12.5px;color:#4A5361;
  min-height:32px;display:flex;align-items:center;font-weight:500;list-style:none}
.panel summary::-webkit-details-marker{display:none}
.panel summary::before{content:"▸";margin-right:6px;font-size:10px;color:#8F959E}
.panel[open] summary::before{content:"▾"}
.panel-body{padding:2px 10px 8px;font-size:12.5px;color:#3A4149;line-height:1.7}
.btn2{display:inline-block;border:1px solid #3379FF;color:#1554CB;border-radius:5px;
  padding:4px 14px;font-size:12.5px;text-decoration:none;background:#fff}
.btn2:hover{background:#EEF3FC}
.btnrow{display:flex;justify-content:center;margin:12px 0 4px}
.btnrow:last-child{margin-bottom:2px}
.pri{display:inline-block;background:#3379FF;color:#fff;border-radius:5px;
     padding:8px 22px;font-size:14px;text-decoration:none;font-weight:500}
.pri:hover{background:#2B66E0}
h1{font-size:15px;color:#1F2329;margin:0 0 2px}
.cap{font-size:12px;color:#8F959E;text-align:center;max-width:520px;line-height:1.6}
details{width:520px}details summary{font-size:12px;color:#8F959E;cursor:pointer;
  padding:6px 0;text-align:center}pre{background:#fff;border:1px solid #E5E7EB;
  border-radius:8px;padding:12px;font-size:11.5px;overflow:auto;max-height:340px}
</style></head><body>
<h1>飞书互动卡片预览（本地模拟渲染 · 未发送）</h1>
<p class="cap">AI产业政策简报 · 单张A/B合并日报卡 · 由真实 plan_cards 输出渲染</p>
"""

_COLOR_CLASS = {"blue": "tt-blue", "purple": "tt-purple", "green": "tt-green",
                "yellow": "tt-yellow", "turquoise": "tt-turquoise",
                "grey": "tt-grey", "wathet": "tt-turq", "orange": "tt-yellow"}


def _render_md(text, out, align=None):
    """渲染CardKit markdown：text_tag、font色、粗体、引用、链接、notation。"""
    s = H.escape(str(text or ""))
    # <text_tag color='x'>label</text_tag> → 色块span（引号兼容&#x27;）
    def tag_repl(m):
        return f'\x01TAG{m.group(1)}\x02{H.escape(m.group(2))}\x03'
    s = re.sub(
        r"&lt;text_tag color=(?:&#x27;|&#39;|'|\")(\w+)(?:&#x27;|&#39;|'|\")&gt;"
        r"(.*?)&lt;/text_tag&gt;",
        tag_repl, s)
    # <font color='x'>…</font> → 彩色span
    def font_repl(m):
        color = {"blue": "#1554CB", "grey": "#8F959E", "green": "#0A7C4A",
                 "red": "#D83931"}.get(m.group(1), "#1F2329")
        return f'<span style="color:{color}">{m.group(2)}</span>'
    s = re.sub(
        r"&lt;font color=(?:&#x27;|&#39;|'|\")(\w+)(?:&#x27;|&#39;|'|\")&gt;"
        r"(.*?)&lt;/font&gt;",
        font_repl, s)
    # 链接 [x](url)
    s = re.sub(r'\[([^\]]+)\]\((https?://[^)\s]+)\)',
               r'<a class="link" href="\2" target="_blank" rel="noopener">\1</a>', s)
    # 粗体
    s = re.sub(r'\*\*(.+?)\*\)', r'<b>\1</b>', s)  # 容错
    s = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', s)
    # 引用块
    if s.startswith("&gt; ") or s.startswith("&gt;"):
        body = re.sub(r'^&gt;\s?', '', s)
        out.append(f'<div class="ev">{body}</div>')
        return
    # 恢复text_tag
    def restore(m):
        c = _COLOR_CLASS.get(m.group(1), "tt-grey")
        return f'<span class="tt {c}">{m.group(2)}</span>'
    s = re.sub(r'\x01TAG(\w+)\x02(.*?)\x03', restore, s)
    style = f' style="text-align:{align}"' if align else ""
    if s.startswith("<span class=\"tt"):
        out.append(f'<div class="tags"{style}>{s}</div>')
    else:
        out.append(f'<div class="md"{style}>{s}</div>')


def render_card(card) -> str:
    h = card["header"]
    parts = ['<div class="frame">',
             f'<div class="h"><div class="t">{H.escape(h["title"]["content"])}</div>'
             f'<div class="s">{H.escape(h["subtitle"]["content"])}</div></div>',
             '<div class="b">']
    for e in card["body"]["elements"]:
        tag = e.get("tag")
        if tag == "hr":
            parts.append('<hr class="hr">')
        elif tag == "markdown":
            _render_md(e.get("content", ""), parts, align=e.get("text_align"))
        elif tag == "collapsible_panel":
            # CardKit折叠面板：灰边圆角，标题"政策原文依据"，默认收起
            title = e.get("header", {}).get("title", {}).get("content", "")
            body = ""
            for sub in e.get("elements", []):
                body += sub.get("text", {}).get("content", "")
            parts.append(
                '<details class="panel"><summary>' + H.escape(title) +
                '</summary><div class="panel-body">' + H.escape(body) +
                "</div></details>")
        elif tag == "button":
            label = e.get("text", {}).get("content", "按钮")
            url = next((b.get("default_url") for b in e.get("behaviors", [])
                        if b.get("type") == "open_url"), "")
            cls = "pri" if e.get("type") in ("primary", "primary_filled") else "btn2"
            fill = ' style="width:100%;text-align:center;display:block"' \
                if e.get("width") == "fill" else ""
            parts.append(f'<div class="btnrow"><a class="{cls}" '
                         f'href="{H.escape(url)}" target="_blank" '
                         f'rel="noopener"{fill}>{H.escape(label)}</a></div>')
        elif tag == "column_set":
            for col in e.get("columns", []):
                for sub in col.get("elements", []):
                    if sub.get("tag") == "button":
                        label = sub.get("text", {}).get("content", "按钮")
                        url = next((b.get("default_url")
                                    for b in sub.get("behaviors", [])
                                    if b.get("type") == "open_url"), "")
                        parts.append(
                            f'<div class="btnrow" style="justify-content:flex-start">'
                            f'<a class="btn2" href="{H.escape(url)}" target="_blank" '
                            f'rel="noopener">{H.escape(label)}</a></div>')
    parts.append("</div></div>")
    return "".join(parts)


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="生成飞书卡片本地预览页（不发送）")
    ap.add_argument("--date", default=None, help="日期 YYYY-MM-DD（默认数据日）")
    args = ap.parse_args()

    cfg = notify_policy.load_notify_config()
    date = args.date
    if not date:
        conn0 = _ro_conn(notify_policy._db_path(cfg))
        date = conn0.execute(
            "SELECT MAX(date(first_seen_at)) FROM policies").fetchone()[0]
        conn0.close()
    # dry-run/预览：站点地址为空时用本地预览地址（仅预览按钮跳转，不代表生产）
    base = str(cfg.get("site_base_url") or "").strip().rstrip("/")
    if not base:
        base = "http://127.0.0.1:8080"

    conn = _ro_conn(notify_policy._db_path(cfg))
    state = NotificationState(":memory:")
    planned, data = plan_cards(conn, date, "preview", state,
                               site_base_url=base,
                               limits=cfg.get("card_limits") or None)
    conn.close()

    parts = [TPL_HEAD]
    if not planned:
        parts.append('<p class="cap">当日无待发正式A/B政策，不生成日报卡片。</p>')
    for pc in planned:
        parts.append(render_card(pc.card))
        # 调试区：完整JSON（折叠，不混入卡片正文）
        parts.append('<details><summary>查看卡片JSON（调试）</summary><pre>' +
                     H.escape(json.dumps(pc.card, ensure_ascii=False, indent=1)) +
                     "</pre></details>")
    parts.append('<p class="cap">本地近似渲染（实际由飞书客户端按CardKit 2.0原生渲染）。'
                 "预览站点地址取本地 127.0.0.1:8080（生产 --send 必须配置真实 "
                 "site_base_url）。未联网、未记账、未发送。</p>")
    parts.append("</body></html>")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("".join(parts), encoding="utf-8")
    print(f"[preview] {OUT}（{len(planned)} 张卡，date={date}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
