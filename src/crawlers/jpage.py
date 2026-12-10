# -*- coding: utf-8 -*-
"""大汉版通 jpage dataproxy 采集器（江苏等省政府门户通用，已验证 2026-10-16）。

POST /module/web/jpage/dataproxy.jsp?page=N&appid=1&webid=1&path=/&columnid=C&unitid=U&webname=W&permissiontype=0
body: startrecord=1&endrecord=60&perpage=20
返回XML内嵌CDATA的 <li><a href title>标题</a><span class=time>2026- 10- 10</span>
"""
import re
from urllib.parse import urljoin
from .base import BaseCrawler, ListItem


class JPageCrawler(BaseCrawler):
    method = "jpage_dataproxy"
    PROXY_PATH = "/module/web/jpage/dataproxy.jsp"

    def scan(self, max_pages: int = None) -> list:
        extra = self.source.get("extra") or {}
        base = extra.get("site_root") or self.base_url.split("/col/")[0]
        columnid = str(extra.get("columnid", ""))
        unitid = str(extra.get("unitid", ""))
        webname = extra.get("webname", "")
        appid = str(extra.get("appid", "1"))
        webid = str(extra.get("webid", "1"))
        path = extra.get("path")   # 山东等站需要绝对路径path
        if not columnid or not unitid:
            raise ValueError("jpage_dataproxy 需要配置 extra.columnid 与 extra.unitid")
        max_pages = max_pages or 1
        headers = {"Referer": self.base_url,
                   "Content-Type": "application/x-www-form-urlencoded"}
        items = []
        for page in range(1, max_pages + 1):
            params = {"page": str(page), "appid": appid, "webid": webid,
                      "path": path or "/", "columnid": columnid, "unitid": unitid,
                      "webname": webname, "permissiontype": "0"}
            body = {"startrecord": str((page - 1) * 20 + 1),
                    "endrecord": str(page * 20 + 40), "perpage": "20"}
            r = self.http_post(base + self.PROXY_PATH, data=body, params=params,
                               headers=headers)
            r.raise_for_status()
            r.encoding = "utf-8"
            page_items = self._parse(r.text, base)
            if not page_items:
                break
            items.extend(page_items)
            if page >= 2:
                break  # 增量监控最多取2页
        return items

    @staticmethod
    def _parse(xml_text: str, base: str) -> list:
        # 每条record的CDATA含 <a href title>标题</a> ... <span class=time>2026- 10- 10</span>
        items = []
        # 兼容两种模板：title属性版与纯文本版；日期span可后置
        # 第二十轮：href/title可能用单引号（山东财政dataproxy）——引号类字符组+双模式
        _A_PAT = ('<a[^>]*href=["\']([^"\']+)["\'][^>]*'
                  '(?:title=["\']([^"\']*)["\'])?[^>]*>\\s*([^<]{4,120})</a>'
                  '(?:.*?<span[^>]*class="time"[^>]*>\\s*(20\\d{2})\\s*-\\s*(\\d{1,2})\\s*-\\s*(\\d{1,2}))?')
        for m in re.finditer(_A_PAT, xml_text, re.S):
            href, title_attr, title_txt, y, mo, d = m.groups()
            href, title_attr, title_txt, y, mo, d = m.groups()
            title = (title_attr or title_txt).strip()
            # 第十六轮：山东dataproxy的title前粘了'">'残留（模板转义），统一剥离
            title = re.sub(r'^"\s*>\s*', '', title)
            if not y:
                # 日期回退：链接URL里的 /art/2026/9/4/
                m2 = re.search(r"/20(\d{2})/(\d{1,2})/(\d{1,2})/", href)
                if m2:
                    y, mo, d = "20" + m2.group(1), m2.group(2), m2.group(3)
            url = urljoin(base + "/", href)
            try:
                pub = f"{int(y):04d}-{int(mo):02d}-{int(d):02d}"
            except (ValueError, TypeError):
                # 第十一轮：无日期链接（导航/分页，y为None）不再中断整批解析
                pub = ""
            if title and url:
                items.append(ListItem(title=title, url=url, published_at=pub))
        return items
