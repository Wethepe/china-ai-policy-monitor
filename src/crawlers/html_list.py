# -*- coding: utf-8 -*-
"""通用HTML列表页采集器。

适用于静态/服务端渲染的政府政策栏目列表页。
配置项（source.extra）：
  item_selector:  包含条目的容器CSS选择器（可空=自动探测）
  link_selector:  条目内链接选择器（可空=容器下所有<a>）
  date_selector:  日期元素选择器（可空=在条目文本中用正则找日期）
  date_pattern:   自定义日期正则（默认覆盖 2026-10-16 / 2026.10.16 / 2026年10月16日）
  base_url:       相对链接基准（默认source_url）
  exclude_hrefs:  排除的链接子串列表
自动探测逻辑：找含≥6个带日期链接的 <ul>/<div>，取最大者。
"""
import re
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from .base import BaseCrawler, ListItem

DATE_PATTERNS = [
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?",
]


class HtmlListCrawler(BaseCrawler):
    method = "html_list"

    def scan(self, max_pages: int = None) -> list:
        max_pages = max_pages or 1
        extra = self.source.get("extra") or {}
        items = []
        for page in range(1, max_pages + 1):
            url = self._page_url(page, extra)
            if not url:
                break
            r = self.http_get(url)
            if r.status_code != 200:
                break
            r.encoding = extra.get("encoding") or r.apparent_encoding or "utf-8"
            page_items = self._parse(r.text, str(r.url), extra)
            if not page_items:
                break
            items.extend(page_items)
        # URL去重
        seen, uniq = set(), []
        for it in items:
            if it.url and it.url not in seen:
                seen.add(it.url)
                uniq.append(it)
        return uniq

    def _page_url(self, page: int, extra: dict):
        tpl = extra.get("page_url_template")
        if tpl:
            return tpl.format(page=page, page0=page - 1)
        if page == 1:
            return self.base_url
        # 常见分页: index_1.html / index_2.html
        m = re.match(r"^(.*/)(index|list)[^/]*\.s?html?$", self.base_url, re.I)
        if m:
            return f"{m.group(1)}index_{page-1}.html"
        m2 = re.match(r"^(.*/)([^/]+\.s?html?)$", self.base_url, re.I)
        if m2:
            return f"{m2.group(1)}index_{page-1}.html"
        return None

    def _parse(self, html: str, page_url: str, extra: dict) -> list:
        soup = BeautifulSoup(html, "lxml")
        containers = []
        sel = extra.get("item_selector")
        if sel:
            containers = soup.select(sel)
            # 多容器聚合：li分散在多个ul时允许匹配多个
            if not containers:
                containers = []
        else:
            auto = self._auto_detect(soup)
            containers = [auto] if auto else []
        links = []
        excl = list(extra.get("exclude_hrefs") or [])

        # 第八轮九：全局排除页脚公共链接（备案/公安/微信）

        excl.extend(["beian.miit.gov.cn", "beian.gov.cn", "mp.weixin.qq.com"])
        for container in containers:
            links.extend(container.select(extra.get("link_selector") or "a[href]"))
        items = []
        for a in links:
            href = (a.get("href") or "").strip()
            title = a.get_text(strip=True)
            # 第十一轮：卡片式<a>内嵌h2+p正文（上海经信委/gg）——
            # title属性即纯标题且是get_text前缀时以其为准，避免标题携带整段正文
            # 第十二轮扩展：子元素带title属性也算（青海工信厅 p.title+同级p.time 混入日期尾巴）
            title_attr = (a.get("title") or "").strip()
            if not title_attr:
                sub = a.find(class_="title") if hasattr(a, "find") else None
                if sub is not None:
                    title_attr = (sub.get("title") or "").strip()
            if title_attr and len(title_attr) >= 8 and title_attr[:12] in title:
                title = title_attr
            if not href or href.startswith(("javascript:", "#", "mailto:")):
                continue
            if any(e in href for e in excl):
                continue
            if len(title) < 8:      # 太短多为栏目导航
                continue
            # 第十轮四：发文机关过滤（成都zwfw类混合列表——非本市发文跳过）
            iss_filter = extra.get("issuer_filter")
            if iss_filter:
                head14 = title[:14]
                if iss_filter not in head14 and re.search(
                        r"(国务院|四川省|中央|重庆市(?!.*成都))", head14) and "成都" not in head14:
                    continue
            # 复验4.3：排除导航类标题（信息公开指南/子栏入口等）
            excl_titles = extra.get("exclude_titles") or []
            if any(e in title for e in excl_titles):
                continue
            # 第六轮：路径白名单（如证监会仅保留正式发布路径）
            # 第九轮七修复：相对路径先join成绝对URL再检查（./202610/被误杀）
            must = extra.get("url_must_contain")
            if must:
                abs_href = href if href.startswith("http") else None
                if abs_href is None and href.startswith("/"):
                    m_origin = re.match(r"https?://[^/]+", extra.get("base_url") or self.base_url or "")
                    abs_href = (m_origin.group(0) + href) if m_origin else href
                elif abs_href is None:
                    m_origin = re.match(r"(https?://[^/]+)/", (extra.get("base_url") or self.base_url) + "/")
                    abs_href = (m_origin.group(1) + "/" + href.lstrip("./")) if m_origin else href
                if not any(m in abs_href for m in must):
                    continue
            # 日期提取（第七轮六）：列表项→兄弟节点→URL路径→title属性→time标签
            pub = ""
            pat = extra.get("date_pattern")
            pats = [pat] if pat else DATE_PATTERNS

            def _try_date(text):
                import datetime as _d

                def _fmt(y, mo, dd):
                    # 真实日历校验：非法日期（如2月30日）返回""而不是原样入库
                    try:
                        return _d.date(int(y), int(mo), int(dd)).strftime("%Y-%m-%d")
                    except ValueError:
                        return ""

                for p in pats:
                    m = re.search(p, text or "")
                    if m:
                        s = _fmt(*m.groups())
                        if s:
                            return s
                # 第八轮七：短日期 MM-DD（证监会等）——补当前年份；
                # 跨年判定（残留缺口整改）：列表不会预告未来——
                # 今年解释若在未来（delta<0）或超出30天回看窗口，
                # 回退上一年解释；两年都非法/超窗则放弃。
                m2 = re.search(r"(?<!\d)(\d{1,2})-(\d{1,2})(?!\d)", text or "")
                if m2:
                    mo, dd = int(m2.group(1)), int(m2.group(2))
                    today = _d.date.today()
                    for year in (today.year, today.year - 1):
                        s = _fmt(year, mo, dd)
                        if not s:
                            continue
                        delta = (today - _d.date(year, mo, dd)).days
                        if 0 <= delta <= 30:
                            return s
                return ""

            # 1) 向上容器（含兄弟span）
            block = a
            for _ in range(4):
                block = block.parent if block else None
                if block is None:
                    break
                pub = _try_date(block.get_text(" ", strip=True))
                if pub:
                    break
            # 2) URL路径日期 /art/2026/10/16/ 或 -2026-10-16-
            if not pub:
                m = (re.search(r"/20(\d{2})[/-](\d{1,2})[/-](\d{1,2})[/_.-]", href)
                     or re.search(r"[?&](?:date|time)=20(\d{2})-?(\d{2})?-?(\d{2})?", href)
                     or re.search(r"t(20\d{2})(\d{2})(\d{2})_", href))   # t20261020_123
                if m and m.lastindex and m.lastindex >= 1:
                    y = "20" + m.group(1) if len(m.group(1)) == 2 else m.group(1)
                    mo = m.group(2) or "1"
                    d = m.group(3) or "1"
                    try:
                        import datetime as _d2
                        pub = _d2.date(int(y), int(mo), int(d)).strftime("%Y-%m-%d")
                    except ValueError:
                        pass
            # 3) a的title/data-date属性
            if not pub:
                for attrk in ("title", "data-date", "data-time"):
                    pub = _try_date(a.get(attrk) or "")
                    if pub:
                        break
            # 4) 兄弟time标签
            if not pub and block is not None:
                tm = block.find("time") if hasattr(block, "find") else None
                if tm is not None:
                    pub = _try_date(tm.get("datetime") or tm.get_text() or "")
            url = urljoin(extra.get("base_url") or page_url, href)
            items.append(ListItem(title=title, url=url, published_at=pub,
                                  issuer=self.source.get("issuer", "")))
        return items

    @staticmethod
    def _auto_detect(soup):
        """找含最多带日期链接的容器。"""
        best, best_score = None, 0
        for ul in soup.find_all(["ul", "div", "table"]):
            links = ul.find_all("a", href=True)
            if len(links) < 6:
                continue
            txt = ul.get_text(" ", strip=True)
            dates = re.findall(r"20\d{2}[-/.年]", txt)
            score = len(dates) + len(links) * 0.5
            # 排除导航容器（无日期）
            if not dates:
                continue
            if score > best_score:
                best, best_score = ul, score
        return best
