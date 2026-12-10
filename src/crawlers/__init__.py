# -*- coding: utf-8 -*-
"""采集器注册表：collection_method -> Crawler类。

新增来源只需在 policy_sources.yaml 中配置，若方法已存在则零代码改动；
新方法在此注册即可，核心流程不变。
"""
from .base import BaseCrawler, ListItem
from .gov_api import GovCnApiCrawler
from .miit_api import MiitApiCrawler
from .nfra_api import NfraApiCrawler
from .shanghai_api import ShanghaiApiCrawler
from .html_list import HtmlListCrawler
from .jpage import JPageCrawler
from .jx_api import JxApiCrawler
from .json_api import JsonApiCrawler
from .jpaas_api import JpaasApiCrawler

CRAWLERS = {
    GovCnApiCrawler.method: GovCnApiCrawler,
    MiitApiCrawler.method: MiitApiCrawler,
    NfraApiCrawler.method: NfraApiCrawler,
    ShanghaiApiCrawler.method: ShanghaiApiCrawler,
    HtmlListCrawler.method: HtmlListCrawler,
    JPageCrawler.method: JPageCrawler,
    JxApiCrawler.method: JxApiCrawler,
    JsonApiCrawler.method: JsonApiCrawler,
    JpaasApiCrawler.method: JpaasApiCrawler,
}


def get_crawler(source: dict) -> BaseCrawler:
    method = source.get("collection_method", "html_list")
    cls = CRAWLERS.get(method)
    if cls is None:
        raise ValueError(f"未注册的采集方式: {method}（可用: {list(CRAWLERS)}）")
    return cls(source)
