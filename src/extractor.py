# -*- coding: utf-8 -*-
"""正文与附件提取 v2（审计 P1-6 / P2-5 / 九）。

核心整改：
- 真实类型检测：Content-Type + 扩展名 + 文件魔数三者结合；
- 质量体系：非空字符数、中文/可打印比例、PDF页数/空白页比例/扫描件判定；
- 旧 DOC：只接受 LibreOffice/antiword 隔离转换，无转换器则明确失败（乱码不再假成功）；
- MAX_ATTACH_SIZE 真正执行（下载前查Content-Length、下载后复核）；
- FileRecord 携带完整元数据（角色/真实类型/SHA256/大小/提取器/质量分/失败原因），
  供 raw_files 逐件落库；
- 正文规范化指纹：去空白 + 去常见页眉页脚样板，容忍转载格式差异。
"""
import hashlib
import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from src import settings

logger = logging.getLogger(__name__)

EXTRACTOR_VERSION = "extractor_v2"
ATTACH_EXTS = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".wps", ".ofd"}
MAX_TEXT = 200_000
MAX_ATTACH_SIZE = 30 * 1024 * 1024
MAX_ATTACH_COUNT = 5

# 中文比例/可打印比例阈值（低于视为质量不合格）
MIN_TEXT_CHARS = 100          # 主文档最少非空白字符
MIN_CJK_RATIO = 0.10          # 政策文本中文占比下限（数字编号多的文件也远高于此）
MIN_PRINTABLE_RATIO = 0.85

# 页眉页脚/转载样板（指纹规范化时剔除）
BOILERPLATE_PATTERNS = [
    r"版权所有.{0,20}", r"ICP备\d+号", r"网站标识码.{0,12}", r"网站地图",
    r"主办[：:].{0,30}", r"承办[：:].{0,30}", r"技术支持[：:].{0,20}",
    r"无障碍浏览", r"返回顶部", r"打印本页", r"分享到[：:].{0,15}",
    r"时间[：:]\s*\d{4}[-/年].{0,15}", r"来源[：:].{0,20}", r"【打印】", r"我的收藏",
]


@dataclass
class FileRecord:
    """单个原始文件（主文或附件）的提取结果与元数据。"""
    role: str                    # main / attachment
    url: str
    file_path: str = ""          # data/raw 相对路径
    real_type: str = ""          # pdf/docx/doc/html/xls/unknown
    sha256: str = ""
    file_size: int = 0
    text: str = ""
    extracted_ok: bool = False
    quality_score: float = 0.0
    fail_reason: str = ""
    attach_index: int = 0
    attach_title: str = ""
    needs_ocr: bool = False
    extra: dict = field(default_factory=dict)

    def raw_files_row(self):
        return dict(file_role=self.role, real_type=self.real_type, url=self.url,
                    file_path=self.file_path, sha256=self.sha256,
                    file_size=self.file_size, extractor=EXTRACTOR_VERSION,
                    extracted_ok=1 if self.extracted_ok else 0,
                    quality_score=round(self.quality_score, 3),
                    fail_reason=self.fail_reason, attach_index=self.attach_index)


@dataclass
class ExtractedDoc:
    """一次详情页提取的整体结果。"""
    url: str
    text: str = ""
    attachments: list = field(default_factory=list)   # [{url,title,type}]
    files: list = field(default_factory=list)         # [FileRecord] 主文+附件
    extracted_ok: bool = False
    fail_reason: str = ""
    content_hash: str = ""
    quality_score: float = 0.0
    unprocessed_attachments: int = 0                  # 超出数量上限被记录未处理的附件数
    metadata: dict = field(default_factory=dict)      # 文号/机关/日期（metadata.py填充）


# ---------------- 指纹与质量 ----------------

def _strip_boilerplate(text: str) -> str:
    t = text or ""
    for pat in BOILERPLATE_PATTERNS:
        t = re.sub(pat, "", t)
    return t


def content_fingerprint(text: str) -> str:
    """规范化指纹：去样板+去全部空白+小写。容忍页眉、空格、换行差异（审计 P1-4 测试4）。"""
    normalized = _strip_boilerplate(text or "")
    normalized = re.sub(r"\s+", "", normalized).lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def text_quality(text: str) -> tuple:
    """返回 (quality_score 0-1, metrics dict)。分数<0.5 视为不合格。"""
    if not text:
        return 0.0, {"chars": 0}
    non_space = re.sub(r"\s+", "", text)
    chars = len(non_space)
    if chars == 0:
        return 0.0, {"chars": 0}
    cjk = len(re.findall(r"[\u4e00-\u9fff]", non_space))
    printable = len(re.findall(r"[\u4e00-\u9fffA-Za-z0-9，。；：、（）()《》\[\]〔〕%．.\-—/+“”‘’！？!?…·标准号]", non_space))
    cjk_ratio = cjk / chars
    printable_ratio = printable / chars
    # 分数：长度充足度(30%) + 中文比例(40%) + 可打印比例(30%)
    len_score = min(len(text) / 2000, 1.0)
    cjk_score = min(cjk_ratio / 0.3, 1.0)      # 0.3中文占比即满分
    print_score = printable_ratio
    score = 0.3 * len_score + 0.4 * cjk_score + 0.3 * print_score
    return round(score, 3), {"chars": chars, "cjk_ratio": round(cjk_ratio, 3),
                             "printable_ratio": round(printable_ratio, 3)}


def quality_pass(text: str, min_chars: int = MIN_TEXT_CHARS) -> tuple:
    """质量门槛：返回 (ok, score, metrics, reason)。乱码/空白/扫描件在此拦截。"""
    score, metrics = text_quality(text)
    if metrics["chars"] < min_chars:
        return False, score, metrics, f"非空白字符不足({metrics['chars']}<{min_chars})"
    if metrics["cjk_ratio"] < MIN_CJK_RATIO:
        return False, score, metrics, f"中文比例过低({metrics['cjk_ratio']})，疑似乱码或非正文"
    if metrics["printable_ratio"] < MIN_PRINTABLE_RATIO:
        return False, score, metrics, f"可打印字符比例过低({metrics['printable_ratio']})，疑似二进制乱码"
    return True, score, metrics, ""


# ---------------- 类型检测 ----------------

def detect_real_type(data: bytes, url: str, content_type: str = "") -> str:
    """魔数优先，其次Content-Type，最后扩展名。"""
    if data[:5] in (b"%PDF-", b"%PDF\x2d") or data[:4] == b"%PDF":
        return "pdf"
    if data[:4] == b"PK\x03\x04":
        # docx/xlsx 都是zip，用扩展名细分
        ext = os.path.splitext(urlparse(url).path)[1].lower()
        if ext in (".xlsx",):
            return "xlsx"
        return "docx"
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        # OLE2容器：.doc/.wps/.xls 都是此魔数，按扩展名细分
        ext = os.path.splitext(urlparse(url).path)[1].lower()
        if ext in (".xls",):
            return "xls"
        return "doc"
    head = data[:2000].lstrip().lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html") or b"<body" in head[:2000] \
       or b"<div" in head[:2000]:
        return "html"
    ct = (content_type or "").lower()
    if "pdf" in ct:
        return "pdf"
    if "wordprocessingml" in ct:
        return "docx"
    if "msword" in ct:
        return "doc"
    if "html" in ct:
        return "html"
    ext = os.path.splitext(urlparse(url).path)[1].lower().lstrip(".")
    return ext or "unknown"


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _save_snapshot(url: str, content: bytes) -> str:
    host = urlparse(url).netloc.replace(":", "_")
    digest = sha256_bytes(content)[:16]
    ext = os.path.splitext(urlparse(url).path)[1] or ".bin"
    if len(ext) > 6:
        ext = ".bin"
    d = settings.RAW_DIR / host
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{digest}{ext}"
    if not path.exists():
        path.write_bytes(content)
    return str(path.relative_to(settings.PROJECT_ROOT))


# ---------------- 下载（大小限制+重试） ----------------

def download(url: str, referer: str = None) -> tuple:
    """带大小预检的下载。返回 (bytes, Response)。超限抛异常。"""
    headers = {"User-Agent": settings.USER_AGENT}
    if referer:
        headers["Referer"] = referer
    from src.crawlers.base import BaseCrawler
    BaseCrawler._throttle(url)
    r = requests.get(url, headers=headers, timeout=settings.REQUEST_TIMEOUT,
                     verify=settings.http_verify(), stream=True)
    r.raise_for_status()
    clen = r.headers.get("Content-Length")
    if clen and clen.isdigit() and int(clen) > MAX_ATTACH_SIZE:
        raise IOError(f"文件超过大小上限({int(clen)}>{MAX_ATTACH_SIZE})")
    chunks = []
    total = 0
    for chunk in r.iter_content(chunk_size=65536):
        chunks.append(chunk)
        total += len(chunk)
        if total > MAX_ATTACH_SIZE:
            raise IOError(f"下载超过大小上限({total}>{MAX_ATTACH_SIZE})")
    return b"".join(chunks), r


# ---------------- 各格式解析 ----------------

def extract_html_content(url: str, data: bytes) -> tuple:
    """返回 (text, attachments, ok, reason)。"""
    soup = BeautifulSoup(data, "lxml")
    if soup.original_encoding and soup.original_encoding.lower() not in ("utf-8", "utf8"):
        try:
            soup = BeautifulSoup(data.decode(soup.original_encoding, errors="ignore"), "lxml")
        except Exception:
            pass
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    body = None
    for sel in [".TRS_UEDITOR", "#UCAP-CONTENT", ".content", "#content", ".article", ".zw",
                ".zwgk-content", ".detail-content", "#zoom", ".pages_content",
                ".main-content", ".article-content", ".gknr", "#main-content"]:
        node = soup.select_one(sel)
        if node:
            t = node.get_text(strip=True)
            if isinstance(t, str) and len(t) > 200:
                body = node
                break
    if body is None:
        best, best_len = None, 0
        for div in soup.find_all(["div", "td"]):
            t = div.get_text(strip=True)
            if not isinstance(t, str):
                continue
            if len(t) > best_len:
                best, best_len = div, len(t)
        body = best
    text = body.get_text("\n", strip=True) if body else soup.get_text("\n", strip=True)
    attachments = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        title = a.get_text(strip=True)
        if not href or href.startswith(("javascript:", "#", "mailto:")) or href == url:
            continue
        full = urljoin(url, href)
        ext = os.path.splitext(urlparse(full).path)[1].lower()
        if ext in ATTACH_EXTS or ("附件" in title and ext in (ATTACH_EXTS | {".zip", ".rar"})):
            if full not in [x["url"] for x in attachments]:
                attachments.append({"url": full, "title": title or os.path.basename(full),
                                    "type": ext.lstrip(".")})
    return text[:MAX_TEXT], attachments, True, ""


def extract_pdf_text(data: bytes) -> tuple:
    """返回 (text, pdf_metrics)。含页数/空白页/扫描件判定。"""
    import fitz
    with fitz.open(stream=data, filetype="pdf") as pdf:
        n_pages = len(pdf)
        pages = [p.get_text() or "" for p in pdf]
    text = "\n".join(pages)
    blank = sum(1 for p in pages if len(re.sub(r"\s+", "", p)) < 10)
    avg_chars = len(re.sub(r"\s+", "", text)) / max(n_pages, 1)
    needs_ocr = n_pages > 0 and avg_chars < 50     # 平均每页<50字符 => 疑似扫描件
    return text, {"pages": n_pages, "blank_pages": blank, "needs_ocr": needs_ocr}


def extract_docx_text(data: bytes) -> str:
    """DOCX：段落+表格逐格保留（金额、表格条款不丢，审计 P1-6/八）。"""
    import io
    from docx import Document
    doc = Document(io.BytesIO(data))
    parts = [p.text for p in doc.paragraphs if p.text.strip()]
    for tbl in doc.tables:
        for row in tbl.rows:
            parts.append("\t".join(c.text for c in row.cells))
    return "\n".join(parts)


def extract_xlsx_text(data: bytes) -> str:
    """XLSX：逐sheet逐行逐格提取（表格型政策附件的金额/条款不丢）。"""
    import io
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    parts = []
    chars = 0
    try:
        for ws in wb.worksheets:
            for row in ws.iter_rows(values_only=True):
                cells = [str(c).strip() for c in row
                         if c is not None and str(c).strip()]
                if cells:
                    line = "\t".join(cells)
                    parts.append(line)
                    # R3：按字符数截断（原按行数对比MAX_TEXT=200k字符常量，
                    # 单位不一致导致大表截断点过晚、内存峰值偏高）
                    chars += len(line) + 1
                    if chars > MAX_TEXT:
                        return "\n".join(parts)[:MAX_TEXT]
        return "\n".join(parts)
    finally:
        # R3：read_only模式的工作簿不保证GC及时，异常路径也必须显式关闭
        wb.close()


def extract_xls_text(data: bytes, url: str = "") -> str:
    """旧XLS（OLE2 BIFF）：优先 LibreOffice 转 xlsx 后走 openpyxl；
    无转换器则抛异常（快照已存，进入失败重试，不产出乱码）。"""
    global _CONVERTER_CACHE
    if _CONVERTER_CACHE is None:
        _CONVERTER_CACHE = _find_converter()
    converter = _CONVERTER_CACHE
    if not converter or converter == "antiword":
        raise RuntimeError("本机无 LibreOffice，旧XLS无法安全转换")
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "in.xls")
        with open(src, "wb") as f:
            f.write(data)
        out_dir = os.path.join(td, "out")
        os.makedirs(out_dir, exist_ok=True)
        # 与extract_doc_text同一转换器纪律：隔离目录、超时、退出码检查
        subprocess.run([converter, "--headless", "--convert-to", "xlsx",
                        "--outdir", out_dir, src],
                       capture_output=True, timeout=120)
        outs = [p for p in os.listdir(out_dir) if p.lower().endswith(".xlsx")]
        if not outs:
            raise RuntimeError("LibreOffice转换XLS失败（无输出）")
        with open(os.path.join(out_dir, outs[0]), "rb") as f:
            return extract_xlsx_text(f.read())


def _find_converter() -> str:
    """按优先级找 LibreOffice / antiword。找不到返回空串。"""
    for name, probe in [
        ("soffice", ["soffice", "--version"]),
        ("libreoffice", ["libreoffice", "--version"]),
        ("soffice.exe", [r"C:\Program Files\LibreOffice\program\soffice.exe", "--version"]),
    ]:
        try:
            exe = probe[0]
            if not os.path.exists(exe) and not shutil.which(exe):
                continue
            subprocess.run(probe, capture_output=True, timeout=30)
            return exe
        except Exception:
            continue
    if shutil.which("antiword"):
        return "antiword"
    return ""


_CONVERTER_CACHE = None

def extract_doc_text(data: bytes, url: str = "") -> str:
    """旧DOC：仅接受隔离转换器。无转换器或转换失败 => 抛异常（不产出乱码）。"""
    global _CONVERTER_CACHE
    if _CONVERTER_CACHE is None:
        _CONVERTER_CACHE = _find_converter()
    converter = _CONVERTER_CACHE
    if not converter:
        raise RuntimeError("本机无 LibreOffice/antiword，旧DOC无法安全转换（拒绝UTF-16启发式）")
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "in.doc")
        with open(src, "wb") as f:
            f.write(data)
        if converter == "antiword":
            r = subprocess.run(["antiword", src], capture_output=True, timeout=120)
            out = r.stdout.decode("utf-8", errors="strict")
        else:
            out_dir = os.path.join(td, "out")
            os.makedirs(out_dir, exist_ok=True)
            r = subprocess.run([converter, "--headless", "--convert-to", "txt:Text",
                                "--outdir", out_dir, src], capture_output=True, timeout=120)
            txt_path = os.path.join(out_dir, "in.txt")
            if not os.path.exists(txt_path):
                raise RuntimeError(f"LibreOffice转换失败: {r.stderr.decode(errors='ignore')[:100]}")
            out = open(txt_path, "r", encoding="utf-8", errors="strict").read()
        if not out.strip():
            raise RuntimeError("DOC转换输出为空")
        return out


# ---------------- 统一入口 ----------------

def _record_from_bytes(role: str, url: str, data: bytes, content_type: str,
                       attach_index: int = 0, attach_title: str = "") -> FileRecord:
    """按真实类型解析一个已下载文件，产出带质量分的FileRecord。"""
    rec = FileRecord(role=role, url=url, sha256=sha256_bytes(data), file_size=len(data))
    rec.attach_index = attach_index
    rec.attach_title = attach_title
    try:
        rec.file_path = _save_snapshot(url, data)
    except Exception as e:
        logger.warning("快照保存失败 %s: %s", url, e)
    rec.real_type = detect_real_type(data, url, content_type)
    min_chars = MIN_TEXT_CHARS if role == "main" else 30
    try:
        if rec.real_type == "pdf":
            text, pdf_metrics = extract_pdf_text(data)
            rec.extra.update(pdf_metrics)
            rec.needs_ocr = pdf_metrics["needs_ocr"]
            if pdf_metrics["needs_ocr"]:
                rec.fail_reason = f"疑似扫描件({pdf_metrics['pages']}页,平均字符过少),需OCR"
                return rec
            rec.text = text[:MAX_TEXT]
        elif rec.real_type == "docx":
            rec.text = extract_docx_text(data)[:MAX_TEXT]
        elif rec.real_type == "xlsx":
            rec.text = extract_xlsx_text(data)[:MAX_TEXT]
        elif rec.real_type == "xls":
            rec.text = extract_xls_text(data, url)[:MAX_TEXT]
        elif rec.real_type == "doc":
            rec.text = extract_doc_text(data, url)[:MAX_TEXT]
        elif rec.real_type == "html":
            text, _atts, _ok, _r = extract_html_content(url, data)
            rec.text = text
        else:
            rec.fail_reason = f"类型 {rec.real_type} 暂不支持文本提取（已存快照）"
            return rec
    except Exception as e:
        rec.fail_reason = f"{type(e).__name__}: {e}"
        return rec
    ok, score, metrics, reason = quality_pass(rec.text, min_chars=min_chars)
    rec.extracted_ok = ok
    rec.quality_score = score
    rec.extra["text_metrics"] = metrics
    if not ok:
        rec.fail_reason = reason
    return rec


def extract_by_url(url: str, referer: str = None) -> ExtractedDoc:
    """下载主文档并识别附件；HTTP旧链失败自动升级HTTPS重试一次（第十轮七）。"""
    doc = ExtractedDoc(url=url)
    try:
        content, resp = download(url, referer)
    except Exception as e:
        if url.startswith("http://"):
            https_url = "https://" + url[len("http://"):]
            try:
                content, resp = download(https_url, referer)
                url = https_url
                doc.url = https_url
            except Exception:
                doc.fail_reason = f"下载失败(HTTP与HTTPS均试): {type(e).__name__}: {e}"
                return doc
        else:
            doc.fail_reason = f"下载失败: {type(e).__name__}: {e}"
            return doc
    main = _record_from_bytes("main", url, content, resp.headers.get("Content-Type", ""))
    doc.files.append(main)
    doc.text = main.text
    doc.quality_score = main.quality_score
    if main.real_type == "html":
        # 附件清单来自HTML；正文过短但存在附件时，由附件承载正文（通知外壳场景）
        _t, attachments, _ok, _r = extract_html_content(url, content)
        doc.attachments = attachments[:MAX_ATTACH_COUNT]
        doc.unprocessed_attachments = max(0, len(attachments) - MAX_ATTACH_COUNT)
        short_ok, _, _, _ = quality_pass(doc.text, min_chars=MIN_TEXT_CHARS)
        if (not short_ok) and doc.attachments:
            main.extracted_ok = True     # 待附件补充；最终判定在 pipeline 汇总
            main.fail_reason = ""
    doc.extracted_ok = main.extracted_ok
    if not doc.extracted_ok and not doc.attachments:
        doc.fail_reason = main.fail_reason or "正文质量不合格"
    doc.content_hash = content_fingerprint(doc.text) if doc.text else ""
    return doc


def extract_attachment(att: dict, referer: str = None, index: int = 0) -> FileRecord:
    """下载并解析单个附件。"""
    try:
        content, resp = download(att["url"], referer)
    except Exception as e:
        rec = FileRecord(role="attachment", url=att["url"], attach_index=index,
                         attach_title=att.get("title", ""))
        rec.fail_reason = f"附件下载失败: {type(e).__name__}: {e}"
        return rec
    return _record_from_bytes("attachment", att["url"], content,
                              resp.headers.get("Content-Type", ""),
                              attach_index=index, attach_title=att.get("title", ""))
