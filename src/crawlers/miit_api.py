# -*- coding: utf-8 -*-
"""工信部政策文件API采集器 v2（审计P1-1修复：category过滤无效，改用发布组+路径双过滤）。

列表: GET https://www.miit.gov.cn/search-front-server/api/search/info
实测有效参数（2026-10-16验证）:
  websiteid=110000000000000&pg=20&p=N&tpl=14&q=
  &selectFields=title,url,docnumber,deploytime,content
  &sortFields=deploytime:desc
  &_cus_eq_publishgroupname=政策文件   <- 关键：发布组过滤（"文件发布"组返回部文件/方案）
返回 data.searchResult.dataResults[].data.{title,url,docnumber,deploytime,content}
配置 extra.url_prefix_whitelist: ["/zwgk/zcwj/"] 只保留政策文件路径（剔除新闻/解读）
"""
import re
import time
from urllib.parse import urljoin
from .base import BaseCrawler, ListItem


class MiitApiCrawler(BaseCrawler):
    method = "miit_api"
    API = "https://www.miit.gov.cn/search-front-server/api/search/info"
    HOST = "https://www.miit.gov.cn"

    def scan(self, max_pages: int = None) -> list:
        max_pages = max_pages or 1
        extra = self.source.get("extra") or {}
        group = extra.get("publishgroupname", "文件发布")
        whitelist = extra.get("url_prefix_whitelist", ["/zwgk/zcwj/"])
        headers = {"Referer": "https://www.miit.gov.cn/search/wjfb.html",
                   "Accept": "application/json, text/javascript, */*; q=0.01"}
        items = []
        for page in range(1, max_pages + 1):
            params = {
                "websiteid": "110000000000000", "pg": "20", "p": str(page),
                "tpl": "14", "q": "",
                "selectFields": "title,url,docnumber,deploytime,content",
                "sortFields": "deploytime:desc",
                "_cus_eq_publishgroupname": group,
            }
            r = self.http_get(self.API, params=params, headers=headers)
            r.raise_for_status()
            res = (r.json().get("data") or {}).get("searchResult") or {}
            rows = res.get("dataResults") or []
            if not rows:
                break
            for row in rows:
                d = row.get("data") or {}
                url = d.get("url") or ""
                if url and not url.startswith("http"):
                    url = urljoin(self.HOST, url)
                # 路径白名单：剔除新闻、解读等非政策路径（审计P1-1核心修复）
                if whitelist and not any(p in url for p in whitelist):
                    continue
                if not url:
                    continue
                ts = d.get("deploytime")
                pub = ""
                if ts and str(ts).isdigit():
                    pub = time.strftime("%Y-%m-%d", time.localtime(int(ts) / 1000))
                content = d.get("content") or ""
                text = re.sub(r"<[^>]+>", "", content)[:500]
                items.append(ListItem(
                    title=(d.get("title") or "").strip(),
                    url=url,
                    published_at=pub,
                    summary=text,
                    doc_number=d.get("docnumber") or "",
                    issuer="工业和信息化部",
                ))
        return items
