# -*- coding: utf-8 -*-
"""第十一轮二：正式元数据补全测试套件（纳入默认离线测试）。

覆盖：NULL补全/NULL不覆盖/冲突不覆盖/相同不记冲突/格式差异非冲突/
重复冲突不无限插入/首次批次保留/seen_count/政策主体不重复。
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, ".")
os.environ.pop("LLM_API_KEY", None)

from src import settings
from src.crawlers.base import ListItem
from src.pipeline import Pipeline


class TestMetadataRefresh(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.db = os.path.join(cls.td.name, "meta.db")
        cls.p = Pipeline(db_path=cls.db)
        cls.src = cls.p.conn.execute(
            "SELECT * FROM sources WHERE source_key='BJ-ZFWJ'").fetchone()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.p.conn.close()
        except Exception:
            pass
        import gc
        gc.collect()

    def _bid(self):
        bid = self.p.conn.execute(
            "INSERT INTO crawl_batches(started_at,trigger) VALUES(datetime('now'),'t')"
        ).lastrowid
        self.p.conn.commit()
        return bid

    def _discover(self, url, title, date, issuer, bid):
        item = ListItem(title=title, url=url, published_at=date, issuer=issuer)
        ex = self.p.conn.execute(
            "SELECT item_id FROM discovered_items WHERE source_id=? AND url=?",
            (self.src["source_id"], url)).fetchone()
        if ex:
            self.p._refresh_existing_metadata(self.src, item, bid)
        else:
            self.p._record_discovery(self.src["source_id"], bid, item,
                                     "candidate", "t", None, "fetch_pending")

    def _row(self, url):
        return self.p.conn.execute(
            "SELECT * FROM discovered_items WHERE url=?", (url,)).fetchone()

    def test_null_filled(self):
        url = "https://t.gov.cn/null-fill.html"
        b1, b2 = self._bid(), self._bid()
        self._discover(url, "政策A", "", "", b1)
        self._discover(url, "政策A", "2026-10-01", "某厅", b2)
        r = self._row(url)
        self.assertEqual(r["published_at"], "2026-10-01")
        self.assertEqual(r["issuer"], "某厅")

    def test_null_not_overwrite(self):
        url = "https://t.gov.cn/null-keep.html"
        b1, b2 = self._bid(), self._bid()
        self._discover(url, "政策B", "2026-09-01", "某局", b1)
        self._discover(url, "政策B", "", "", b2)
        r = self._row(url)
        self.assertEqual(r["published_at"], "2026-09-01")
        self.assertEqual(r["issuer"], "某局")

    def test_conflict_not_overwrite(self):
        url = "https://t.gov.cn/conflict.html"
        b1, b2 = self._bid(), self._bid()
        self._discover(url, "政策C", "2026-09-01", "某委", b1)
        self._discover(url, "政策C", "2025-01-01", "他机关", b2)
        r = self._row(url)
        self.assertEqual(r["published_at"], "2026-09-01", "冲突不得覆盖")
        n = self.p.conn.execute(
            "SELECT COUNT(*) FROM metadata_conflicts WHERE url=?", (url,)).fetchone()[0]
        self.assertGreaterEqual(n, 1, "冲突须写入冲突表")

    def test_same_no_conflict(self):
        url = "https://t.gov.cn/same.html"
        b1, b2 = self._bid(), self._bid()
        self._discover(url, "政策D", "2026-08-01", "某办", b1)
        n0 = self.p.conn.execute("SELECT COUNT(*) FROM metadata_conflicts").fetchone()[0]
        self._discover(url, "政策D", "2026-08-01", "某办", b2)
        n1 = self.p.conn.execute("SELECT COUNT(*) FROM metadata_conflicts").fetchone()[0]
        self.assertEqual(n1, n0, "相同值不记冲突")

    def test_format_diff_not_conflict(self):
        """空格/全角空格/U+2002等格式差异不算真实冲突。"""
        url = "https://t.gov.cn/format.html"
        b1, b2 = self._bid(), self._bid()
        self._discover(url, "政策 E测试", "2026-08-01", "某　厅", b1)
        n0 = self.p.conn.execute("SELECT COUNT(*) FROM metadata_conflicts").fetchone()[0]
        self._discover(url, "政策\u2002E 测试", "2026-08-01", "某厅", b2)
        n1 = self.p.conn.execute("SELECT COUNT(*) FROM metadata_conflicts").fetchone()[0]
        self.assertEqual(n1, n0, "格式差异不应记为冲突")

    def test_duplicate_conflict_no_infinite_insert(self):
        """同一冲突重复出现不得无限插入完全相同记录。"""
        url = "https://t.gov.cn/dup-conflict.html"
        b1 = self._bid()
        self._discover(url, "政策F", "2026-07-01", "甲", b1)
        for _ in range(3):
            self._discover(url, "政策F", "2025-01-01", "乙", self._bid())
        n = self.p.conn.execute(
            "SELECT COUNT(*) FROM metadata_conflicts WHERE url=? AND field_name=? "
            "AND old_value=? AND new_value=?",
            (url, "published_at", "2026-07-01", "2025-01-01")).fetchone()[0]
        self.assertEqual(n, 1, "相同冲突只保留一条")


class TestFirstSeenPreservation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.p = Pipeline(db_path=os.path.join(cls.td.name, "fs.db"))
        cls.src = cls.p.conn.execute(
            "SELECT * FROM sources WHERE source_key='BJ-ZFWJ'").fetchone()

    def test_first_batch_and_seen_count(self):
        url = "https://t.gov.cn/first-seen.html"
        def bid():
            b = self.p.conn.execute(
                "INSERT INTO crawl_batches(started_at,trigger) VALUES(datetime('now'),'t')"
            ).lastrowid
            self.p.conn.commit()
            return b
        b1, b2, b3 = bid(), bid(), bid()
        item = lambda: ListItem(title="政策G", url=url, published_at="2026-06-01", issuer="x")
        for b in (b1, b2, b3):
            ex = self.p.conn.execute(
                "SELECT 1 FROM discovered_items WHERE source_id=? AND url=?",
                (self.src["source_id"], url)).fetchone()
            if ex:
                self.p._refresh_existing_metadata(self.src, item(), b)
            else:
                self.p._record_discovery(self.src["source_id"], b, item(),
                                         "candidate", "t", None, "fetch_pending")
        r = self.p.conn.execute(
            "SELECT batch_id, last_seen_batch_id, seen_count FROM discovered_items "
            "WHERE url=?", (url,)).fetchone()
        self.assertEqual(r["batch_id"], b1, "首次批次保持")
        self.assertEqual(r["last_seen_batch_id"], b3, "最后批次更新")
        self.assertEqual(r["seen_count"], 3)
        # 重复发现不新增政策主体
        n = self.p.conn.execute(
            "SELECT COUNT(*) FROM policies WHERE canonical_url=?", (url,)).fetchone()[0]
        self.assertLessEqual(n, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
