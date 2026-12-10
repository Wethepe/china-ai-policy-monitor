# -*- coding: utf-8 -*-
"""上海市统一政策发布平台API采集器（已验证 2026-10-16）。

POST https://www.shanghai.gov.cn/gwk/policy/page  body: {"pageNum":N,"pageSize":20}
返回 data.records[]: title/displayDate/publishDate/indexNo(docNum)/attrs.agency/
     attrs.zwPDFId / businessId
详情页: https://www.shanghai.gov.cn/zhengce/detail/{businessId} (SPA)
PDF: attrs.zwPDFName 命名的资源在 /cmsres/policy_resources/{businessId}/.../xxx.pdf
     详情链接用于canoncial_url；正文提取时从详情页API拿正文。
详情API: POST /gwk/policy/detail?businessId=...（备用：直接解析PDF）
"""
import json
from .base import BaseCrawler, ListItem

from src import settings


class ShanghaiApiCrawler(BaseCrawler):
    method = "shanghai_api"
    API = "https://www.shanghai.gov.cn/gwk/policy/page"

    def scan(self, max_pages: int = None) -> list:
        max_pages = max_pages or 1
        headers = {"Referer": "https://www.shanghai.gov.cn/zhengce/list",
                   "Content-Type": "application/json", "Accept": "application/json"}
        extra = self.source.get("extra") or {}
        # 审计P1-1修复：区级政策过滤。exclude_district=True时剔除区级发文机构。
        exclude_district = extra.get("exclude_district", False)
        items = []
        for page in range(1, max_pages + 1):
            r = self.http_post(self.API, json_body={"pageNum": page, "pageSize": 20},
                               headers=headers)
            r.raise_for_status()
            d = r.json()
            data = d.get("data") or {}
            rows = data.get("records") or []
            if not rows:
                break
            for rec in rows:
                bid = rec.get("businessId")
                if not bid:
                    continue
                attrs = rec.get("attrs") or {}
                doc_no = rec.get("indexNo") or ""
                pub = (rec.get("publishDate") or rec.get("displayDate") or "")[:10]
                summary = attrs.get("summary") or attrs.get("excerpt") or ""
                agency = attrs.get("agency") or attrs.get("documentAgency") or ""
                title = (rec.get("title") or "").strip()
                if exclude_district:
                    import re as _re
                    pat = extra.get("district_title_regex") or                         r"(黄浦|徐汇|长宁|静安|普陀|虹口|杨浦|闵行|宝山|嘉定|浦东新|金山|松江|青浦|奉贤|崇明)区"
                    if _re.search(r"(区人民政府|区数据局|区科委|区发展改革委|区财政局|"
                                  r"区金融局|区商务委|区教育局|区卫生健康委)", agency)                        or _re.search(pat, title) or _re.search(r"区", agency):
                        continue
                items.append(ListItem(
                    title=title,
                    url=f"https://www.shanghai.gov.cn/zhengce/detail/{bid}",
                    published_at=pub,
                    summary=str(summary)[:500],
                    doc_number=doc_no,
                    issuer=agency,
                    extra={"businessId": bid, "siteId": rec.get("siteId") or "0113"},
                ))
        return items

    @staticmethod
    def fetch_detail(business_id: str, site_id: str = "0113") -> dict:
        """详情API: 返回 txt(正文HTML)/attaches(附件列表)/indexNo。"""
        import requests as rq
        r = rq.post("https://www.shanghai.gov.cn/gwk/policy/detail",
                    json={"businessId": business_id, "siteId": site_id},
                    headers={"Content-Type": "application/json",
                             "Referer": "https://www.shanghai.gov.cn/zhengce/list",
                             "User-Agent": "Mozilla/5.0"},
                    timeout=25, verify=settings.http_verify())
        d = r.json()
        return (d.get("data") or {}) if d.get("code") == 0 else {}
