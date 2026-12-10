# -*- coding: utf-8 -*-
"""初步领域筛选引擎：基于强触发词、组合触发、弱关联词 + 排除规则。

输出三档：
- candidate 明确候选（标题/摘要命中强触发词，或组合规则在同一语义单元共现）
- uncertain 待确认（弱关联词 + 文件性质信号，或P1来源+宽泛科技标题）
- excluded  排除（明显无关）
"""
import re
from dataclasses import dataclass, field


@dataclass
class ScreenResult:
    result: str                 # candidate / uncertain / excluded
    reason: str                 # 命中说明（入库留档）
    hit_domains: list = field(default_factory=list)  # 命中的领域码
    hit_keywords: list = field(default_factory=list)


def _contains(text: str, keywords: list) -> list:
    return [k for k in keywords if k and k.lower() in text.lower()]


def split_units(title: str, summary: str) -> list:
    """语义单元：标题整体 + 摘要按句切分。组合规则要求同单元共现。"""
    units = []
    if title:
        units.append(title)
    if summary:
        for s in re.split(r"[。；！？!?\n；]", summary):
            s = s.strip()
            if len(s) >= 6:
                units.append(s)
    return units


class Screener:
    def __init__(self, rules: dict):
        self.strong: dict = rules.get("strong_triggers", {})
        self.combos: dict = rules.get("combo_triggers", {})
        self.weak: list = rules.get("weak_triggers", [])
        self.weak_ctx: list = rules.get("weak_upgrade_contexts", [])
        self.exclusions: list = rules.get("title_exclusions", [])

    def screen(self, title: str, summary: str = "", source_type: str = "P2") -> ScreenResult:
        title = (title or "").strip()
        summary = (summary or "").strip()

        # 0) 第十轮七：领导人指示/讲话/批示类新闻不作政策主体
        if re.search(r"(习近平|总理|主席|总书记).{0,15}(作出|发表|重要)(指示|讲话|批示|署名文章)",
                     title) or re.search(r"重要指示精神", title):
            return ScreenResult("excluded", "领导人活动新闻（指示/讲话），非政策主体")

        # 1) 排除规则（标题命中排除词 => excluded；强触发词可覆盖）
        strong_title_hits = []
        for dom, kws in self.strong.items():
            hits = _contains(title, kws)
            if hits:
                strong_title_hits.append((dom, hits))
        excl_hits = _contains(title, self.exclusions)
        if excl_hits and not strong_title_hits:
            return ScreenResult("excluded", f"标题命中排除词: {','.join(excl_hits)}")

        # 2) 强触发：标题命中
        if strong_title_hits:
            doms = sorted({d for d, _ in strong_title_hits})
            kws = sorted({k for _, hits in strong_title_hits for k in hits})
            return ScreenResult("candidate", f"标题命中强触发词[{','.join(doms)}]: {'、'.join(kws[:6])}", doms, kws)

        # 3) 强触发：摘要命中（弱于标题，仍为candidate）
        strong_sum_hits = []
        for dom, kws in self.strong.items():
            hits = _contains(summary, kws)
            if hits:
                strong_sum_hits.append((dom, hits))
        if strong_sum_hits:
            doms = sorted({d for d, _ in strong_sum_hits})
            kws = sorted({k for _, hits in strong_sum_hits for k in hits})
            return ScreenResult("candidate", f"摘要命中强触发词[{','.join(doms)}]: {'、'.join(kws[:6])}", doms, kws)

        # 4) 组合触发：同一语义单元共现
        units = split_units(title, summary)
        for dom, rule in self.combos.items():
            a = rule.get("any_of", [])
            b = rule.get("with_any_of", [])
            for unit in units:
                ha = _contains(unit, a)
                hb = _contains(unit, b)
                if ha and hb:
                    return ScreenResult(
                        "candidate",
                        f"组合触发[{dom}]: {ha[0]} × {hb[0]}（同一语义单元共现）",
                        [dom], [ha[0], hb[0]],
                    )

        # 5) 弱关联 + 文件性质信号 => uncertain
        weak_hits = _contains(title, self.weak) + _contains(summary[:300], self.weak)
        ctx_hits = _contains(title, self.weak_ctx)
        if weak_hits and ctx_hits:
            return ScreenResult(
                "uncertain",
                f"弱关联词({'、'.join(sorted(set(weak_hits))[:4])}) + 规划/政策类标题({'、'.join(ctx_hits[:3])})，待正文确认",
            )
        # P1正式政策栏目 + 弱关联词（即使无规划词，正式文件仍值得核验）
        if source_type == "P1" and weak_hits:
            return ScreenResult("uncertain", f"P1来源 + 弱关联词: {'、'.join(sorted(set(weak_hits))[:4])}，待正文确认")

        # 6) P1来源的科技/产业类标题兜底（避免漏掉标题无AI词的重要综合政策）
        if source_type == "P1" and ctx_hits and re.search(r"科技|产业|创新|数字|智能|经济", title):
            return ScreenResult("uncertain", f"P1来源 + 政策性质标题({ctx_hits[0]})，送正文核验")
# 6b) P2来源申报/征集/方案兜底（复验评测FN修复：部门P2通知常无AI词但承载AI专项）
        if source_type == "P2" and re.search(
                r"(征集|申报|揭榜|榜单|专项|示范|场景|揭榜挂帅|遴选|认定)", title)                 and re.search(r"科技|技术|智能|数字|产业|创新|场景|互联网|数据", title):
            return ScreenResult("uncertain", "P2来源+申报/征集/专项类标题，送正文核验")

        # 6c0) 第六轮六：P1来源政策性质文件不永久排除（召回优先）。
        if source_type == "P1" and ctx_hits:
            return ScreenResult("uncertain",
                                "P1来源+政策性质文件(" + ctx_hits[0] + ")，第六轮召回优先保留")

        # 6c) 第四轮七：P1正式政策宽泛标题→待确认（正文强词确认路径）。
        # 覆盖"场景创新/战略性新兴产业/未来产业/新质生产力/高质量发展/若干措施/
        # 行动方案/产业支持"类标题——仅进uncertain等正文核验，不直接纳入；
        # 普通金融/绿色金融/一般企业扶持由正文的AI强词/组合规则把关。
        if source_type == "P1" and re.search(
                r"(场景创新|战略性新兴产业|未来产业|新质生产力|高质量发展|"
                r"若干措施|行动方案|产业支持|产业创新|科技创新|科技金融)", title):
            return ScreenResult("uncertain",
                                "P1来源+宽泛政策标题(场景创新/新兴产业/措施类)，待正文核验")

        return ScreenResult("excluded", "未命中任何触发规则")
