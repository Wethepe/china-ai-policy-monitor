# -*- coding: utf-8 -*-
"""国务院政策文件库API采集器（已验证 2026-10-16）。

接口: POST https://sousuo.www.gov.cn/search-gov/data
参数: t=zhengcelibrary, dataTypeId=170, sort=pubtime
返回: searchVO.catMap.gongwen.listVO[] 含 title/url/pubtimeStr/puborg/summary
分页: 每页20条，接口无显式page参数（首页足够增量监控，按时间排序）。
"""
from urllib.parse import urlencode
from .base import BaseCrawler, ListItem
import logging

logger = logging.getLogger(__name__)


class GovCnApiCrawler(BaseCrawler):
    method = "gov_api"
    API = "https://sousuo.www.gov.cn/search-gov/data"

    def scan(self, max_pages: int = None) -> list:
        headers = {
            "Referer": "https://sousuo.www.gov.cn/sousuo/search.shtml?code=17da70961a7&searchWord=%E6%94%BF%E7%AD%96",
            "Origin": "https://sousuo.www.gov.cn",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
        }
        data = urlencode({
            "t": "zhengcelibrary",
            "q": "",
            "timetype": "timeqb",
            "sort": "pubtime",
            "sortType": "0",
            "searchfield": "",
            "childtype": "subitem",
            "sitecode": "bm0100000002",
            "dataTypeId": "170",
            "isContains": "1",
        }).encode("utf-8")
        r = self.http_post(self.API, data=data, headers=headers)
        r.raise_for_status()
        d = r.json()
        svo = d.get("searchVO") or {}
        items = []
        for cat in (svo.get("catMap") or {}).values():
            for vo in cat.get("listVO") or []:
                url = vo.get("url") or ""
                title = (vo.get("title") or "").replace("<em>", "").replace("</em>", "")
                # 第十轮七：要闻/新闻路径不作政策候选（yaowen=国务院要闻）
                if "/yaowen/" in url:
                    continue
                pt = (vo.get("pubtimeStr") or "").replace(".", "-")  # 2026.10.08 -> 2026-10-08
                items.append(ListItem(
                    title=title,
                    url=url,
                    published_at=pt,
                    summary=(vo.get("summary") or "").replace("<em>", "").replace("</em>", "")[:500],
                    issuer=vo.get("puborg") or "",
                    extra={"doc_number": vo.get("pubtimeStr") and "" or ""},
                ))
        # 去重（多cat可能重复）
        seen, uniq = set(), []
        for it in items:
            if it.url and it.url not in seen:
                seen.add(it.url)
                uniq.append(it)
        return uniq
