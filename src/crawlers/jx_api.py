# -*- coding: utf-8 -*-
"""江西政务JSON API采集器（第七轮验证 2026-10-20）。

POST https://www.{host}/searchManuscript
body: {"current":N,"pageSize":20,"channelTreeIds":["{channelId}"],
       "title":"","Contenthtml":"","isSearchHighlight":false}
返回 data.results[]: title/urls.pc(相对路径)/pubDate/metadata(含文号xxgk_filenumber、
成文日期xxgk_cwrq、发文机构xxgk_fbjg)/summary
配置 extra: {api_host, channel_id}
"""
import json
import re
from .base import BaseCrawler, ListItem


class JxApiCrawler(BaseCrawler):
    method = "jx_api"

    def scan(self, max_pages: int = None) -> list:
        extra = self.source.get("extra") or {}
        host = extra.get("api_host", "https://www.jiangxi.gov.cn")
        channel_id = str(extra.get("channel_id", ""))
        if not channel_id:
            raise ValueError("jx_api需要extra.channel_id（页面源码channelId）")
        headers = {"Content-Type": "application/json",
                   "Referer": self.base_url,
                   "User-Agent": "Mozilla/5.0",
                   "X-Requested-With": "XMLHttpRequest"}
        items = []
        max_pages = max_pages or 1
        for page in range(1, max_pages + 1):
            body = {"current": page, "pageSize": 20,
                    "channelTreeIds": [channel_id],
                    "title": "", "Contenthtml": "",
                    "isSearchHighlight": False}
            r = self.http_post(host + "/searchManuscript", json_body=body,
                               headers=headers)
            r.raise_for_status()
            d = r.json()
            rows = (d.get("data") or {}).get("results") or []
            if not rows:
                break
            for row in rows:
                title = (row.get("title") or "").strip()
                urls_raw = row.get("urls")
                url = ""
                try:
                    urls = json.loads(urls_raw) if isinstance(urls_raw, str) else (urls_raw or {})
                    url = urls.get("pc") or ""
                except Exception:
                    url = ""
                if url and not url.startswith("http"):
                    url = host + url
                if not url:
                    # 兜底：用id构造content页
                    rid = row.get("id")
                    if rid:
                        url = f"{host}/jxsrmzf/pc/content/content_{rid}.html"
                pub = str(row.get("pubDate") or "")[:10]
                # metadata含文号/机构
                doc_no, issuer = "", ""
                try:
                    meta = json.loads(row.get("metadata") or "{}")
                    doc_no = meta.get("xxgk_filenumber") or ""
                    issuer = meta.get("xxgk_fbjg") or ""
                except Exception:
                    pass
                summary = re.sub(r"\s+", " ", row.get("summary") or "")[:500]
                if title and url:
                    items.append(ListItem(
                        title=title, url=url, published_at=pub,
                        summary=summary, doc_number=doc_no, issuer=issuer))
        return items
