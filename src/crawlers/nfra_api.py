# -*- coding: utf-8 -*-
"""国家金融监督管理总局API采集器（已验证 2026-10-16）。

菜单API: GET /cbircweb/item/getWebMenuItem?lang=CN  (政策法规=923下的926; 规范性文件=928)
文档API: GET /cbircweb/DocInfo/SelectDocByItemUUIdsAndChild?itemUUId={id}&pageIndex=N&pageSize=M
详情页: https://www.nfra.gov.cn/cn/view/pages/{itemName路径}/ItemDetail.html?docId={docId}&itemId={itemUUId}
        实测可用: /cn/view/pages/governmentDetail.html?docId=xxx 需要从列表页链接确认;
        稳定路径: /govn/view/pages/index/index.html#/items/928... (动态)
        => 使用静态详情URL: https://www.nfra.gov.cn/cn/view/pages/ItemDetail.html?docId={docId}&itemId={itemUUId}
"""
from .base import BaseCrawler, ListItem
import logging

from src import settings

logger = logging.getLogger(__name__)


class NfraApiCrawler(BaseCrawler):
    method = "nfra_api"
    HOST = "https://www.nfra.gov.cn"
    API = "https://www.nfra.gov.cn/cbircweb/DocInfo/SelectDocByItemUUIdsAndChild"

    def scan(self, max_pages: int = None) -> list:
        extra = self.source.get("extra") or {}
        item_uuid = str(extra.get("itemUUId", "928"))  # 默认: 政策法规>规章规范性文件
        max_pages = max_pages or 1
        headers = {"Referer": f"{self.HOST}/cn/view/pages/index/index.html",
                   "Accept": "application/json"}
        items = []
        for page in range(1, max_pages + 1):
            params = {"itemUUId": item_uuid, "pageIndex": page,
                      "pageSize": "20", "lang": "CN"}
            r = self.http_get(self.API, params=params, headers=headers)
            r.raise_for_status()
            d = r.json()
            if d.get("rptCode") != 200:
                break
            rows = d.get("data") or []
            if not rows:
                break
            for doc in rows:
                doc_id = doc.get("docId")
                if not doc_id:
                    continue
                url = (f"{self.HOST}/cn/view/pages/ItemDetail.html?docId={doc_id}"
                       f"&itemId={item_uuid}")
                pub = (doc.get("publishDate") or "")[:10]
                items.append(ListItem(
                    title=(doc.get("docSubtitle") or "").strip(),
                    url=url,
                    published_at=pub,
                    summary=(doc.get("docSummary") or "")[:500],
                    issuer="国家金融监督管理总局",
                    extra={"docId": doc_id},
                ))
        return items

    @staticmethod
    def fetch_detail(doc_id: int) -> dict:
        """详情API: 返回 docClob(正文HTML)/documentNo/attachmentInfoVOList。"""
        import requests as rq
        headers = {"Referer": f"{NfraApiCrawler.HOST}/cn/view/pages/ItemDetail.html",
                   "User-Agent": "Mozilla/5.0"}
        r = rq.get(f"{NfraApiCrawler.HOST}/cbircweb/DocInfo/SelectByDocId",
                   params={"docId": doc_id}, headers=headers, timeout=25,
                   verify=settings.http_verify())
        d = r.json()
        return (d.get("data") or {}) if d.get("rptCode") == 200 else {}
