# -*- coding: utf-8 -*-
"""政策元数据解析 v2（LLM富化轮）：文号、发文机关（含联合发文）、成文/发布日期。

发文单位提取采用确定性优先级链（不依赖LLM猜测）：
  1. official_api   官方接口返回的发文机关；
  2. text_head      政策正文开头的发文机关串；
  3. text_tail      正文结尾落款单位（含多机关多日期）；
  4. title          正式政策标题（含转发文件取原发文机关）；
  5. html_metadata  网页结构化元数据（当前采集链路未入库，暂缺省）；
  6. source_column  来源栏目所属部门——只作线索，绝不自动当作实际发文单位。

修复重点：
- "X部等五部门"类缩略联合发文：提取具体机关，标记joint_abbrev需人工补全名单；
- "五部门办公厅（秘书局"类错误切割：括注剥离 + 机关后缀校验；
- 顿号/空格/"会同"/"联合"连接的联合发文拆分；
- 转发文件区分转发单位（forwarding_agency）与原发文单位；
- 每个结果带 normalized 名称、来源、置信度与原文证据（supporting_text）。
"""
import re
from dataclasses import dataclass, field


@dataclass
class IssuerEvidence:
    name: str                     # 提取到的原文机关名
    normalized: str               # 规范化机关名（去办公厅/内设司局等）
    source: str                   # official_api/text_head/text_tail/title/llm/manual
    confidence: float             # 0~1
    supporting_text: str = ""     # 原文证据（标题或正文片段）


@dataclass
class PolicyMetadata:
    doc_number: str = ""
    doc_number_norm: str = ""
    issuers: list = field(default_factory=list)     # 全部发文机关名（第一个为主办）
    issuer_evidence: list = field(default_factory=list)  # [IssuerEvidence]
    issuer_flags: dict = field(default_factory=dict)     # joint_abbrev/forwarding_agency等
    effective_date: str = ""                        # 成文日期 YYYY-MM-DD
    published_at: str = ""                          # 发布日期


# 文号：机构简称 + 〔年份〕+ 序号 + 号。兼容【】[]（）等括号变体。
DOCNUM_RE = re.compile(
    r"([\u4e00-\u9fa5][\u4e00-\u9fa5A-Za-z]{1,14})\s*[〔\[【（(]\s*(20\d{2})\s*[〕\]】）)]\s*"
    r"[第]?\s*(\d{1,5})\s*[第]?\s*号")
# 简单文号（第X号）
DOCNUM_SIMPLE_RE = re.compile(r"第\s*(\d{1,5})\s*号")

ISSUE_SUFFIX = re.compile(
    r"(人民政府|办公厅|发展和改革委员会|发展和改革委|发展改革委|发改委|改革委|"
    r"工业和信息化厅|工业和信息化局|"
    r"经济和信息化厅|经济和信息化局|科技厅|科学技术厅|科技局|科学技术局|科学技术委员会|"
    r"财政厅|财政局|数据局|大数据局|大数据发展管理局|网信办|互联网信息办公室|金融办|"
    r"金融工作办公室|金融监管局|国资委|国有资产监督管理委员会|通信管理局|"
    r"中国人民银行|国家外汇管理局|监管局|证监局|金融监督管理总局|管理委员会|管委会|"
    r"管理局|监察委员会|卫生健康委|卫生健康局|教育厅|教育局|人力资源和社会保障厅|"
    r"人力资源和社会保障局|住房和城乡建设部|住房和城乡建设厅|住房和城乡建设局|"
    r"交通运输部|交通运输厅|交通运输局|农业农村部|农业农村厅|农业农村局|商务部|"
    r"市场监管总局|市场监督管理总局|市场监督管理局|"
    r"能源局|粮食和物资储备局|矿山安全监察局|国家移民管理局|海关总署|税务总局|"
    r"统计局|气象局|测绘局|文物局|版权局|广电总局|广播电视局|文化和旅游部|"
    r"文化和旅游厅|应急部|应急管理部|应急管理厅|司法部|司法厅|公安部|民政部|"
    r"民委|民族事务委员会|退役军人事务部|审计署|中国科学院|中国工程院|中国社科院|"
    r"委员会|厅|局|办|部|署|行|会|社|院|总署|总局|管理局)")
# 白名单：不以常规后缀结尾但确为发文机关的名称
ISSUE_WHITELIST = {
    "中共中央", "国务院", "中央军委", "国家监委", "最高人民法院", "最高人民检察院",
    "中央网信委", "中央财办", "中央金融委", "中央科技委",
}
# 规范化时剥离的内设机构尾巴（发文机关的办公厅/司局代章 → 上级机关）：
# 在 normalize_issuer 中按后缀逐个剥离，见函数实现。
# "等N部门"缩略联合发文（含中文数字）
JOINT_ABBREV_RE = re.compile(r"等?[一二两三四五六七八九十百\d]+\s*个?\s*(?:部门|单位|机构)")
CN_NUM_RE = re.compile(r"[一二两三四五六七八九十百\d]+\s*个?\s*(?:部门|单位|机构)")

DATE_PATTERNS = [
    (re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日"), "cn"),
    (re.compile(r"(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})"), "iso"),
]


def _fmt_date(y, m, d):
    """真实日历校验：'2026年13月45日'/'2026-02-30' 这类非法日期返回空串，
    避免污染下游 ORDER BY published_at 与 date() 函数（对抗审查P2-6）。"""
    try:
        import datetime as _d
        return _d.date(int(y), int(m), int(d)).strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return ""


# 引用句式（第三轮#3）："按照/根据/依据《…》（机关〔年〕号）"——括注内的
# 文号属于被引用的依据文件，不是本政策自身的文号。判定逻辑见
# extract_doc_number 内的前缀检查（闭书名号紧跟开括号 + 引导词）。
CITATION_CONTEXT_RE = re.compile(
    r"[《][^《》]{2,60}[》]\s*[（(]\s*[\u4e00-\u9fa5][\u4e00-\u9fa5A-Za-z]{1,14}"
    r"\s*[〔\[【（(]\s*20\d{2}\s*[〕\]】）)]\s*[第]?\s*\d{1,5}\s*[第]?\s*号\s*[）)]")


def extract_doc_number(title: str, text_head: str) -> str:
    """从标题/正文头部提取文号原文。

    第三轮#3整改：排除引用句式——"按照《…》（X号）"中括注的文号属于
    依据文件而非本政策。曾致藏财教〔2018〕76号挂在11份互不相同的
    西藏申报指南上（既污染展示文号又干扰层2判重）。
    """
    for source in (title or "", (text_head or "")[:4000]):
        for m in DOCNUM_RE.finditer(source):
            org, year, num = m.groups()
            # 命中点往前看：若文号处于"《…》（"括注内（紧邻闭书名号），
            # 或往前60字符内存在"按照/根据/依据《…》（"引用结构，跳过
            start = m.start()
            prefix = source[max(0, start - 80):start]
            if re.search(r"[》]\s*[（(]\s*$", prefix):
                continue    # 《…》（X号）括注式引用
            if re.search(r"(按照|根据|依据|遵照|贯彻|落实)\S{0,6}[《]", prefix[-40:]
                         if prefix else "") and re.search(
                    r"[》]\s*[（(]\s*[\u4e00-\u9fa5]{0,14}\s*[〔\[【]", prefix):
                continue    # "按照《…》（机关〔年〕号）"引用句式
            return f"{org}〔{year}〕{num}号"
    return ""


# ---------------------------------------------------------------- 机关名工具
def normalize_issuer(name: str) -> str:
    """规范化机关名：去空白/括注，剥离办公厅/内设司局尾巴。"""
    n = re.sub(r"\s+", "", str(name or ""))
    n = re.sub(r"[（(][^（）()]*[)）]?$", "", n)          # 尾部括注
    n = re.sub(r"(办公厅|办公室|秘书局|综合司)$", "", n)   # 内设机构代章
    n = re.sub(r"等[一二两三四五六七八九十百\d]+个?部门$", "", n)
    return n or str(name or "").strip()


def _is_issuer_like(part: str) -> bool:
    p = re.sub(r"\s+", "", part)
    if not (3 <= len(p) <= 30):
        return False
    if p in ISSUE_WHITELIST:
        return True
    if CN_NUM_RE.fullmatch(p):                # "五部门"、"三个单位"
        return False
    if re.search(r"[。！？；：:，,《》]", p):  # 含标点的是句子片段
        return False
    return bool(ISSUE_SUFFIX.search(p))


def split_joint_issuers(segment: str):
    """把联合发文机关串拆成具体机关列表。

    处理顿号/逗号/空格/"会同"/"联合"/"与"连接；剥离括注；
    "X部等五部门"保留X部并标记缩略。返回 (parts, joint_abbrev)。
    """
    joint_abbrev = False
    seg = str(segment or "").strip()
    # 剥离括注（如"办公厅（秘书局）"整体按括注前内容处理）
    seg = re.sub(r"[（(][^（）()]*[)）]", "", seg)
    # "X等五部门"缩略：先把"等N部门"切掉，保留前面具体机关
    if JOINT_ABBREV_RE.search(seg):
        joint_abbrev = True
        seg = JOINT_ABBREV_RE.sub("", seg)
    parts = re.split(r"[　\s、，,]|会同|联合|与(?=[\u4e00-\u9fa5]{2,28}(?:关于|印发|印发|发布|$))",
                     seg)
    out, seen = [], set()
    for p in parts:
        p = p.strip(" 　·．.、；;，,")
        # 剥离分割残余的谓词尾巴（机关名不会以这些词结尾）
        p = re.sub(r"(关于|关于印发|印发|发布的?|转发)$", "", p).strip()
        if not p:
            continue
        if not _is_issuer_like(p):
            # 缩略残余（如单独"五部门"）忽略
            continue
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out, joint_abbrev


def _mk_evidence(parts, source, confidence, supporting) -> list:
    return [IssuerEvidence(name=p, normalized=normalize_issuer(p), source=source,
                           confidence=confidence, supporting_text=supporting[:200])
            for p in parts]


# ---------------------------------------------------------------- 各优先级提取
def _from_api(api_issuer: str):
    if not (api_issuer or "").strip():
        return []
    parts, abbrev = split_joint_issuers(api_issuer)
    return _mk_evidence(parts, "official_api", 0.9 if not abbrev else 0.75,
                        api_issuer.strip())


# 谓词锚点：先找"关于/印发"等词，再向前取有限窗口分析机关串，
# 避免嵌套量词在长中文串上灾难性回溯。
_HEAD_VERB_RE = re.compile(r"(关于|关于印发|印发|发布的|转发)")


def _from_text_head(text_head: str):
    head = (text_head or "")[:400].strip()
    if not head:
        return []
    m = _HEAD_VERB_RE.search(head)
    if not m:
        return []
    # 机关串只会在谓词前120字内
    seg_zone = head[max(0, m.start() - 120):m.start()]
    # 丢弃句子边界之后的内容（发文机关串不含句号/换行）
    seg_zone = re.split(r"[。！？；;\n]", seg_zone)[-1]
    if not seg_zone:
        return []
    parts, abbrev = split_joint_issuers(seg_zone)
    if not parts:
        return []
    return _mk_evidence(parts, "text_head", 0.85 if not abbrev else 0.7,
                        seg_zone + m.group(0)[:4])


def _from_text_tail(full_text: str):
    """正文结尾落款：日期行之前的连续机关行（联合发文多机关多日期全收）。"""
    tail = (full_text or "")[-1500:].strip()
    if not tail:
        return []
    lines = [ln.strip() for ln in re.split(r"[\n\r]+", tail) if ln.strip()]
    found, seen = [], set()
    for ln in lines:
        ln_clean = ln.strip("　 ")
        if DATE_PATTERNS[0][0].search(ln_clean) or DATE_PATTERNS[1][0].search(ln_clean):
            continue                                  # 日期行跳过，继续收机关行
        parts, _ = split_joint_issuers(ln_clean)
        for p in parts:
            if p not in seen:
                seen.add(p)
                found.append(p)
    # 只保留靠近末尾的落款：取最后出现日期之前的机关群（简化：全部收集已按序去重）
    if not found:
        return []
    supporting = "；".join(found[:6]) + "（落款）"
    return _mk_evidence(found, "text_tail", 0.75, supporting)


_FORWARD_RE = re.compile(r"^(.{2,30}?)\s*(?:关于)?(?:批转|转发)")
_TITLE_INNER_RE = re.compile(r"《([\u4e00-\u9fa5（）()]{2,28})关于")


def _from_title(title: str):
    t = (title or "").strip()
    if not t:
        return [], ""
    forwarding = ""
    if "转发" in t:
        fm = _FORWARD_RE.search(t)
        if fm:
            fwd_parts, _ = split_joint_issuers(fm.group(1))
            forwarding = fwd_parts[0] if fwd_parts else fm.group(1).strip("关于")
        # 原发文机关优先取书名号内层"《XX关于…》"
        inner = _TITLE_INNER_RE.search(t)
        target = inner.group(1) if inner else t.split("转发", 1)[-1]
        parts, abbrev = split_joint_issuers(target)
        ev = _mk_evidence(parts, "title", 0.7 if not abbrev else 0.6,
                          (inner.group(0) if inner else t)[:200])
        return ev, forwarding
    # 普通标题："A（、B）关于…"——谓词锚定+有限窗口，避免灾难性回溯
    m = _HEAD_VERB_RE.search(t)
    if not m or m.start() == 0:
        return [], ""
    seg = t[max(0, m.start() - 120):m.start()]
    seg = re.split(r"[。！？；;\n]", seg)[-1]
    if not seg:
        return [], ""
    parts, abbrev = split_joint_issuers(seg)
    if not parts:
        return [], ""
    # 标题机关段必须整体像机关串：所有部分都通过机关校验（split已保证），
    # 且段内不含明显句子词（防"商务部关于加快推进科技兴商的意见"类误切）
    if not abbrev and any(len(p) > 24 for p in parts):
        return [], ""
    return _mk_evidence(parts, "title", 0.8 if not abbrev else 0.65,
                        seg + "关于"), ""


def extract_issuers_evidence(title: str, full_text: str, api_issuer: str = "",
                             source_dept: str = "") -> tuple:
    """确定性优先级链提取发文单位。

    返回 (evidences, flags)。flags: {joint_abbrev, forwarding_agency,
    source_dept_hint, needs_review}。source_dept只进hint，绝不进issuers。
    """
    flags = {"joint_abbrev": False, "forwarding_agency": "",
             "source_dept_hint": (source_dept or "").strip(), "needs_review": False}
    evidences = _from_api(api_issuer or "")
    if not evidences:
        evidences = _from_text_head((full_text or "")[:800])
    if not evidences:
        evidences = _from_text_tail(full_text or "")
    if not evidences:
        title_ev, forwarding = _from_title(title or "")
        evidences = title_ev
        flags["forwarding_agency"] = forwarding
    # 标题成功但正文头/落款提示转发单位时，也补记转发单位线索
    if not flags["forwarding_agency"] and "转发" in (title or ""):
        _, fwd = _from_title(title or "")
        flags["forwarding_agency"] = fwd
    for ev in evidences:
        if ev.confidence < 0.8:
            flags["joint_abbrev"] = True
    if not evidences:
        flags["needs_review"] = True          # 无任何确定性来源，待人工/LLM补充
    if flags["forwarding_agency"]:
        # 转发场景：原机关来自标题内层，置信度有限
        flags["needs_review"] = flags["needs_review"] or len(evidences) == 0
    return evidences, flags


# 兼容旧接口：纯字符串列表
def extract_issuers(title: str, text_head: str, api_issuer: str = "") -> list:
    evidences, _ = extract_issuers_evidence(title, (text_head or ""), api_issuer)
    return [e.name for e in evidences][:8]


def extract_dates(text_head: str) -> tuple:
    """返回 (成文日期, 发布日期)。成文日期优先取文号附近/文末落款。"""
    head = (text_head or "")[:6000]
    effective, published = "", ""
    m = re.search(r"成文日期[：:\s]*(20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|20\d{2}[-/.]\d{1,2}[-/.]\d{1,2})", head)
    if m:
        for pat, _ in DATE_PATTERNS:
            mm = pat.search(m.group(1))
            if mm:
                effective = _fmt_date(*mm.groups())
                break
    m2 = re.search(r"发布日期[：:\s]*(20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|20\d{2}[-/.]\d{1,2}[-/.]\d{1,2})", head)
    if m2:
        for pat, _ in DATE_PATTERNS:
            mm = pat.search(m2.group(1))
            if mm:
                published = _fmt_date(*mm.groups())
                break
    if not effective:
        # 文末落款后的日期（落款机关+日期）
        for pat, _ in DATE_PATTERNS:
            all_m = list(pat.finditer(head))
            if all_m:
                effective = _fmt_date(*all_m[-1].groups())
                break
    return effective, published


def parse_policy_metadata(title: str, full_text: str, api_issuer: str = "",
                          api_doc_number: str = "",
                          source_dept: str = "") -> PolicyMetadata:
    text_head = (full_text or "")[:8000]
    doc_number = api_doc_number or extract_doc_number(title, text_head)
    evidences, flags = extract_issuers_evidence(title, full_text, api_issuer,
                                                source_dept)
    effective, published = extract_dates(text_head)
    return PolicyMetadata(
        doc_number=doc_number,
        issuers=[e.name for e in evidences][:8],
        issuer_evidence=evidences[:8],
        issuer_flags=flags,
        effective_date=effective, published_at=published)
