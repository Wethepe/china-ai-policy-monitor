# -*- coding: utf-8 -*-
"""JSON接口采集器（第十二轮新增）。

适用于列表数据直接由 .json / REST接口返回的站点（湖北财政厅 qtzd.json 等）。
配置项（source.extra）：
  api_url:        接口地址（默认source_url）
  method:         GET/POST（默认GET）
  data_path:      JSON取数路径，点分（如 "data" / "result.records"），默认"data"
  fields:         字段映射：title/url/date/issuer/doc_number
  params/headers: 附加请求参数
返回ListItem列表；不做分页（增量监控取首屏即可，接口通常全量返回）。
"""
import json
import re
from src import settings
from .base import BaseCrawler, ListItem


class JsonApiCrawler(BaseCrawler):
    method = "json_api"

    def scan(self, max_pages: int = None) -> list:
        extra = self.source.get("extra") or {}
        api_url = extra.get("api_url") or self.base_url
        method = (extra.get("method") or "GET").upper()
        headers = {"User-Agent": "Mozilla/5.0", **(extra.get("headers") or {})}
        timeout = float(extra.get("timeout", 0)) or None
        # 第十三轮：湖南api等服务端截断/读超时——带重试（2次，间隔2s）
        import time as _time
        last_err = None
        for attempt in range(3):
            try:
                # 第十三轮：基类timeout固定25s——湖南api长响应需extra.timeout自定义；
                # 直连requests（节流手动生效，UA/头沿用headers）
                self._throttle(api_url)
                import requests as _rq
                req_timeout = timeout or settings.REQUEST_TIMEOUT
                if method == "POST":
                    r = _rq.post(api_url, data=extra.get("payload"),
                                 params=extra.get("params"),
                                 timeout=req_timeout,
                                 verify=settings.http_verify(), headers=headers)
                else:
                    r = _rq.get(api_url, params=extra.get("params"),
                                timeout=req_timeout,
                                verify=settings.http_verify(), headers=headers)
                r.raise_for_status()
                payload = r.json()
                break
            except Exception as e:  # JSON截断/读超时
                last_err = e
                if attempt < 2:
                    _time.sleep(2)
        else:
            raise last_err

        data_path = extra.get("data_path", "data")
        node = payload
        if data_path:  # 空串=顶层即列表（TRS articleList.json）
            for key in data_path.split("."):
                if isinstance(node, dict):
                    node = node.get(key)
                else:
                    node = None
                if node is None:
                    break
        if not isinstance(node, list):
            raise ValueError(f"json_api: 路径 {data_path!r} 未命中列表（得到 {type(node).__name__}）")

        f = extra.get("fields") or {}
        get_t, get_u = f.get("title", "FILENAME"), f.get("url", "URL")
        get_d, get_i = f.get("date", "PUBDATE"), f.get("issuer", "PUBLISHER")
        get_n = f.get("doc_number", "FILENUM")

        def _field(rec: dict, spec: str):
            """取字段：支持点分嵌套（如 urls.pc）；中途遇JSON字符串自动展开。"""
            node = rec
            for key in spec.split("."):
                if isinstance(node, str) and node.startswith("{"):
                    try:
                        import json as _j
                        node = _j.loads(node)  # TRS urls: '{"pc":"/path"}'
                    except Exception:
                        return ""
                if not isinstance(node, dict):
                    return ""
                node = node.get(key)
            if isinstance(node, str):
                return node.strip()
            return str(node).strip() if node is not None else ""

        items, seen = [], set()
        for rec in node:
            if not isinstance(rec, dict):
                continue
            title = _field(rec, get_t)
            url = _field(rec, get_u)
            if not title or len(title) < 8 or not url or url in seen:
                continue
            seen.add(url)
            if url.startswith("/"):
                # 第十三轮：extra.url_origin优先（湖南API在api.hunan.gov.cn，
                # 文章路径却属于gxt.hunan.gov.cn——必须显式指定回源站点）
                origin = (extra.get("url_origin")
                          or api_url.split("/")[0] + "//" + api_url.split("/")[2])
                url = origin + url
            raw_date = _field(rec, get_d)
            # 第十三轮：毫秒时间戳（湖南api publishedTime=1794523944000）转YYYY-MM-DD
            if re.fullmatch(r"\d{12,13}", raw_date):
                ts = int(raw_date) / 1000.0
                import datetime as _dt
                raw_date = _dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
            items.append(ListItem(
                title=title, url=url,
                published_at=raw_date[:10],
                issuer=_field(rec, get_i),
                doc_number=_field(rec, get_n),
            ))
        limit = extra.get("max_items")
        if limit:
            items = items[: int(limit)]
        return items
