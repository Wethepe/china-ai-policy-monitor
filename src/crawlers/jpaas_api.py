# -*- coding: utf-8 -*-
"""浙江 jpaas 自研CMS采集器（第十四轮新增）。

浙江省级部门（财政厅/发改委等）自研CMS：栏目页为壳，
GET /api-gateway/jpaas-publish-server/front/page/build/unit
参数（页面<script>标签的queryData属性）：
  webId / tplSetId / pageId（栏目页ID）/ pageType=column / tagId=当前栏目列表 / editType=null / parseType=bulidstatic
返回 {"data": {"html": "<li><a>标题</a><span>日期</span>..."}}——html按html_list逻辑解析。
配置项（source.extra）：
  web_id / tpl_set_id / page_id（必填，取自栏目页<script>的queryData）
  api_path（默认/api-gateway/jpaas-publish-server/front/page/build/unit）
"""
import re
import json
from .base import BaseCrawler, ListItem
from .html_list import HtmlListCrawler


class JpaasApiCrawler(BaseCrawler):
    method = "jpaas_api"

    DEFAULT_API = "/api-gateway/jpaas-publish-server/front/page/build/unit"

    def scan(self, max_pages: int = None) -> list:
        extra = self.source.get("extra") or {}
        web_id = str(extra.get("web_id", ""))
        page_id = str(extra.get("page_id", ""))
        tpl = extra.get("tpl_set_id", "")
        if not (web_id and page_id):
            raise ValueError("jpaas_api 需要配置 extra.web_id 与 extra.page_id"
                             "（取自栏目页<script>的queryData属性）")
        origin = extra.get("url_origin") or self.base_url.split("/col/")[0]
        api = origin + (extra.get("api_path") or self.DEFAULT_API)
        params = {
            "parseType": "bulidstatic", "webId": web_id, "tplSetId": tpl,
            "pageType": "column", "tagId": extra.get("tag_id", "当前栏目列表"),
            "editType": "null", "pageId": page_id,
        }
        headers = {"User-Agent": "Mozilla/5.0", "Referer": self.base_url,
                   "Accept": "application/json"}
        r = self.http_get(api, params=params, headers=headers)
        r.raise_for_status()
        d = r.json()
        if not d.get("success"):
            raise ValueError(f"jpaas_api: {d.get('message')}")
        html = ((d.get("data") or {}).get("html")) or ""
        if not html:
            return []

        # 复用html_list的解析逻辑（构造伪source走其_parse）
        pseudo = dict(self.source)
        pseudo["source_url"] = self.base_url
        pseudo["extra"] = dict(extra)
        pseudo["extra"].setdefault("base_url", origin)
        return HtmlListCrawler(pseudo)._parse(html, self.base_url, pseudo["extra"])
