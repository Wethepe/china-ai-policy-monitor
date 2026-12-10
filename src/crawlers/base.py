# -*- coding: utf-8 -*-
"""采集器基类与通用HTTP工具。"""
import time
import logging
import requests
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from src import settings

logger = logging.getLogger(__name__)

_last_request_ts = {}


@dataclass
class ListItem:
    """扫描阶段获得的条目（不下载正文）。"""
    title: str
    url: str
    published_at: str = ""      # YYYY-MM-DD
    summary: str = ""
    doc_number: str = ""
    issuer: str = ""
    extra: dict = field(default_factory=dict)


class BaseCrawler(ABC):
    method = "base"             # 与 sources.collection_method 对应

    def __init__(self, source: dict):
        self.source = source
        self.base_url = source["source_url"]

    # ---- HTTP ----
    @staticmethod
    def _throttle(url: str):
        host = requests.utils.urlparse(url).netloc
        elapsed = time.time() - _last_request_ts.get(host, 0)
        delay = settings.REQUEST_DELAY
        if elapsed < delay:
            time.sleep(delay - elapsed)
        _last_request_ts[host] = time.time()

    @classmethod
    def http_get(cls, url: str, **kw) -> requests.Response:
        cls._throttle(url)
        headers = kw.pop("headers", {}) or {}
        headers.setdefault("User-Agent", settings.USER_AGENT)
        headers.setdefault("Accept-Language", "zh-CN,zh;q=0.9")
        r = requests.get(url, headers=headers, timeout=settings.REQUEST_TIMEOUT,
                         verify=settings.http_verify(), **kw)
        return r

    @classmethod
    def http_post(cls, url: str, data=None, json_body=None, **kw) -> requests.Response:
        cls._throttle(url)
        headers = kw.pop("headers", {}) or {}
        headers.setdefault("User-Agent", settings.USER_AGENT)
        return requests.post(url, headers=headers, data=data, json=json_body,
                             timeout=settings.REQUEST_TIMEOUT,
                             verify=settings.http_verify(), **kw)

    @abstractmethod
    def scan(self, max_pages: int = None) -> list:
        """扫描来源，返回 ListItem 列表（最新在前）。"""
        ...
