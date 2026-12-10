# -*- coding: utf-8 -*-
"""单元测试：初筛引擎 + 标题规范化 + LLM输出校验。运行: python -m tests.test_screener"""
import sys
import unittest

sys.path.insert(0, ".")

from src.settings import load_rules, normalize_title
from src.screener import Screener
from src.classifier import Classifier


class TestScreener(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sc = Screener(load_rules())

    def test_strong_trigger_title(self):
        r = self.sc.screen("北京市促进通用人工智能创新发展的若干措施", "", "P1")
        self.assertEqual(r.result, "candidate")
        self.assertIn("01", r.hit_domains)

    def test_compute_power(self):
        r = self.sc.screen("关于印发《某省算力基础设施发展规划》的通知",
                           "统筹全省数据中心与算力调度布局", "P1")
        self.assertEqual(r.result, "candidate")

    def test_combo_finance(self):
        r = self.sc.screen("关于开展2026年度科技型企业信贷风险补偿资金池申报的通知",
                           "支持科技创新企业融资", "P2")
        self.assertEqual(r.result, "candidate")
        self.assertIn("03", r.hit_domains)

    def test_combo_same_unit_required(self):
        # 不同句分别出现两个词 => 不触发组合（语义关系要求）
        r = self.sc.screen("关于召开科技创新大会的通知",
                           "会议介绍了制造领域数字化成效。会后发布了信贷支持政策。", "P2")
        self.assertNotEqual(r.result, "candidate")

    def test_weak_upgrade_uncertain(self):
        r = self.sc.screen("国务院关于印发《数字经济发展规划》的通知",
                           "部署数字经济数字化转型任务", "P1")
        self.assertEqual(r.result, "uncertain")

    def test_p1_policy_fallback(self):
        # P1 + 规划类标题（无AI词）=> 待确认（防漏）
        r = self.sc.screen("某省人民政府关于印发某产业发展规划的通知", "", "P1")
        self.assertIn(r.result, ("uncertain", "candidate"))

    def test_exclusion_party(self):
        r = self.sc.screen("关于召开全局党建工作会议的通知", "", "P2")
        self.assertEqual(r.result, "excluded")

    def test_exclusion_procurement(self):
        r = self.sc.screen("某某厅招标公告", "", "P2")
        self.assertEqual(r.result, "excluded")

    def test_strong_overrides_exclusion(self):
        # 强触发词覆盖排除词（重要政策不因“公告”字样漏掉）
        r = self.sc.screen("关于发布人工智能产业支持政策申报公告的通知", "", "P2")
        self.assertEqual(r.result, "candidate")

    def test_ai_application(self):
        r = self.sc.screen("关于人工智能赋能制造业高质量发展的实施方案", "", "P1")
        self.assertEqual(r.result, "candidate")
        self.assertTrue(set(r.hit_domains) & {"01", "05"})

    def test_gov_ai_plus(self):
        r = self.sc.screen("教育部等五部门关于印发《“人工智能+教育”行动计划》的通知", "", "P1")
        self.assertEqual(r.result, "candidate")

    def test_irrelevant(self):
        r = self.sc.screen("关于调整住房公积金缴存基数下限的通知", "", "P1")
        self.assertEqual(r.result, "excluded")

    def test_empty_title(self):
        r = self.sc.screen("", "", "P2")
        self.assertEqual(r.result, "excluded")


class TestNormalizeTitle(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(normalize_title("《北京市AI政策》 "), "北京市ai政策")

    def test_fullwidth(self):
        self.assertEqual(normalize_title("（2026）５号"), "(2026)5号")

    def test_whitespace(self):
        # 全角空格转为半角空格后被清除
        self.assertEqual(normalize_title("a b　c\nd"), "abcd")


class TestClassifierValidation(unittest.TestCase):
    def test_validate_ok(self):
        raw = '{"is_policy": true, "relevance": "A", "primary_domain": "02", "domains": ["02"], "tags": ["智算中心"], "summary": "s", "evidence": ["加快智算中心建设"], "reason": "r", "needs_review": false}'
        d = Classifier._validate(raw, "北京市支持人工智能产业发展。加快智算中心建设。")
        self.assertIsNotNone(d)
        self.assertEqual(d["primary_domain"], "02")

    def test_validate_fenced(self):
        inner = ('{"is_policy": true, "relevance": "B", "primary_domain": "03", '
                 '"domains": ["03"], "tags": [], "summary": "s", '
                 '"evidence": ["支持人工智能产业发展"], "reason": "r", '
                 '"needs_review": true}')
        raw = '```json' + chr(10) + inner + chr(10) + '```'
        d = Classifier._validate(raw, "北京市支持人工智能产业发展。加快智算中心建设。")
        self.assertIsNotNone(d)
    def test_validate_bad_relevance(self):
        raw = '{"is_policy": true, "relevance": "X", "primary_domain": "02", "domains": ["02"], "tags": [], "summary": "", "evidence": [], "reason": "", "needs_review": false}'
        self.assertIsNone(Classifier._validate(raw, "北京市支持人工智能产业发展。加快智算中心建设。"))

    def test_validate_bad_domain(self):
        raw = '{"is_policy": true, "relevance": "A", "primary_domain": "07", "domains": ["07"], "tags": [], "summary": "", "evidence": [], "reason": "", "needs_review": false}'
        self.assertIsNone(Classifier._validate(raw, "北京市支持人工智能产业发展。加快智算中心建设。"))

    def test_validate_missing_key(self):
        raw = '{"is_policy": true, "relevance": "A"}'
        self.assertIsNone(Classifier._validate(raw, "北京市支持人工智能产业发展。加快智算中心建设。"))

    def test_validate_primary_added_to_domains(self):
        raw = ('{"is_policy": true, "relevance": "A", "primary_domain": "05", '
               '"domains": ["01"], "tags": [], "summary": "s", '
               '"evidence": ["支持人工智能产业发展"], "reason": "r", '
               '"needs_review": false}')
        d = Classifier._validate(raw, "北京市支持人工智能产业发展。加快智算中心建设。")
        self.assertIsNotNone(d)
        self.assertIn("05", d["domains"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
