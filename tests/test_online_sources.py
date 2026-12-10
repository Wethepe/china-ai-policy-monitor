# -*- coding: utf-8 -*-
"""第十一轮五：在线集成测试——每源独立探测，独立记录 PASS/FAIL/SKIP。

运行: python -m unittest tests.test_online_sources -v
每个来源单独探测（不再全局一个网络判定导致全部SKIP）；
SKIP写明具体原因；超时/403/412/521/SSL分别记录。
"""
import os
import sys
import unittest

sys.path.insert(0, ".")


def _probe_source(source_id):
    """单源探测：返回(PASS/FAIL/SKIP, detail)。低频，仅列表第1页。"""
    import requests
    import urllib3
    urllib3.disable_warnings()
    try:
        from src import settings
        from src.crawlers import get_crawler
        s = next(x for x in settings.load_sources()
                 if x.get("source_id") == source_id)
        items = get_crawler(s).scan(max_pages=1)
        if len(items) >= 5:
            return "PASS", "%d条" % len(items)
        return "FAIL", "仅%d条(<5)" % len(items)
    except requests.exceptions.ConnectTimeout:
        return "SKIP", "连接超时"
    except requests.exceptions.ReadTimeout:
        return "SKIP", "读取超时"
    except requests.exceptions.SSLError as e:
        return "SKIP", "SSL失败: %s" % str(e)[:50]
    except requests.exceptions.ProxyError:
        return "SKIP", "代理错误（本机网络限制）"
    except requests.exceptions.HTTPError as e:
        code = getattr(getattr(e, "response", None), "status_code", None)
        if code in (403, 412, 521):
            return "SKIP", "HTTP %d 反爬/限流" % code
        return "FAIL", "HTTP错误: %s" % str(e)[:60]
    except Exception as e:
        return "FAIL", "%s: %s" % (type(e).__name__, str(e)[:60])


class TestOnlineSourcesPerSource(unittest.TestCase):
    """每源独立判定——一源失败不影响其他源的PASS判定。"""

    def _check(self, source_id):
        outcome, detail = _probe_source(source_id)
        if outcome == "PASS":
            self._testPassed = True
        elif outcome == "SKIP":
            self.skipTest("SKIP(%s): %s" % (source_id, detail))
        else:
            self.fail("FAIL(%s): %s" % (source_id, detail))

    def test_wuxi_online(self):
        self._check("WX-GXJ-GGGS")

    def test_csrc_online(self):
        self._check("CN-CSRC-GFXWJ")

    def test_xinjiang_online(self):
        self._check("XJ-GXT-TZGG")

    def test_dalian_online(self):
        self._check("DL-KJJ-SY")

    def test_tibet_online(self):
        self._check("XZ-STI-TZGG")


def generate_report():
    """生成在线测试机器可读报告（PASS/FAIL/SKIP分列）。"""
    import json
    from pathlib import Path
    sources = ["WX-GXJ-GGGS", "CN-CSRC-GFXWJ", "XJ-GXT-TZGG", "DL-KJJ-SY", "XZ-STI-TZGG"]
    report = {"PASS": [], "FAIL": [], "SKIP": []}
    for sid in sources:
        outcome, detail = _probe_source(sid)
        report[outcome].append({"source": sid, "detail": detail})
    out = Path("data/reports/online_test_results.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return report


if __name__ == "__main__":
    unittest.main(verbosity=2)
