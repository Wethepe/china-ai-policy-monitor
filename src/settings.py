# -*- coding: utf-8 -*-
"""全局配置 v3：路径、.env安全加载、LLM供应商无关计费、重试策略。

第四轮整改要点：
- .env本地加载（python-dotenv；OS环境变量优先于.env；无.env时进入rule_test）；
- 权威数据库路径 data/policies_live.db（历史库 policies/policies_v2/
  policies_v3/policies_pilot/policies_llm_pilot 均为只读历史，绝不写入）；
- LLM计费改为输入/输出分价（供应商无关），上限与单次条数限制全部可配置。
- 严禁在任何日志/输出中打印 LLM_API_KEY。
"""
import os
import re
from pathlib import Path

import yaml

# ---- .env 安全加载（OS环境变量优先）----
PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"
DATA_DIR = PROJECT_ROOT / "data"
RAW_DIR = PROJECT_ROOT / "data" / "raw"
LOG_DIR = PROJECT_ROOT / "logs"

try:
    from dotenv import load_dotenv
    # override=False: OS环境变量优先于.env
    load_dotenv(PROJECT_ROOT / ".env", override=False)
except ImportError:
    # 无python-dotenv时降级：手读.env（同样OS优先）
    env_file = PROJECT_ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:   # OS优先
                os.environ[k] = v

# ---- 权威数据库（对抗审查P2-5：默认与daily/enrich/notify一致）----
# 运行真库为 data/policies_live.db（daily/enrich/notify/site 全部使用它）；
# stats/query/show 等手动CLI也默认指向它，避免查询到几乎空的旧库。
# 历史库只读保留：policies / policies_v2 / policies_v3 / policies_pilot /
# policies_llm_pilot / *_trial 均不写入。
DB_PATH = Path(os.environ.get("POLICY_DB_PATH", DATA_DIR / "policies_live.db"))

# ---- LLM配置（OpenAI兼容；密钥只经环境/.env，绝不打印）----
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
LLM_MODEL = os.environ.get("LLM_MODEL", "gpt-4o-mini")
LLM_ENABLED = bool(LLM_API_KEY)
LLM_MIN_INTERVAL = float(os.environ.get("LLM_MIN_INTERVAL", "0.5"))
LLM_MAX_ATTEMPTS = int(os.environ.get("LLM_MAX_ATTEMPTS", "3"))
# 并发LLM调用数（网络IO并发；SQLite写仍串行。智谱flash档位建议3-4）
LLM_CONCURRENCY = int(os.environ.get("LLM_CONCURRENCY", "3"))

# ---- 供应商无关的分层计费（第四轮五）----
LLM_INPUT_PRICE_PER_1M = float(os.environ.get("LLM_INPUT_PRICE_PER_1M", "0"))
LLM_OUTPUT_PRICE_PER_1M = float(os.environ.get("LLM_OUTPUT_PRICE_PER_1M", "0"))
LLM_MAX_BATCH_COST = float(os.environ.get("LLM_MAX_BATCH_COST", "2"))
LLM_COST_CURRENCY = os.environ.get("LLM_COST_CURRENCY", "CNY")
LLM_MAX_ITEMS_PER_RUN = int(os.environ.get("LLM_MAX_ITEMS_PER_RUN", "5"))   # 首批5条
LLM_MAX_OUTPUT_TOKENS = int(os.environ.get("LLM_MAX_OUTPUT_TOKENS", "4000"))

# 抓取/提取重试
FETCH_MAX_ATTEMPTS = int(os.environ.get("POLICY_FETCH_MAX_ATTEMPTS", "3"))
RETRY_BACKOFF_BASE = int(os.environ.get("POLICY_RETRY_BACKOFF_BASE", "600"))

REQUEST_TIMEOUT = int(os.environ.get("POLICY_HTTP_TIMEOUT", "25"))
REQUEST_DELAY = float(os.environ.get("POLICY_HTTP_DELAY", "1.0"))
MAX_PAGES_PER_RUN = int(os.environ.get("POLICY_MAX_PAGES", "3"))
# 对抗审查P3-16：政府站点证书链杂乱，默认宽容；全部verify用法统一引用
# 此开关（设 POLICY_HTTP_VERIFY_SSL=1 可整体启用严格校验），
# 避免散落的 verify=False 被copy-paste扩散到新代码。
HTTP_VERIFY_SSL = os.environ.get("POLICY_HTTP_VERIFY_SSL", "0") == "1"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def http_verify() -> bool:
    """requests verify 参数的唯一来源；关闭时静默InsecureRequestWarning。"""
    if not HTTP_VERIFY_SSL:
        try:
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        except Exception:
            pass
    return HTTP_VERIFY_SSL


def load_yaml(name: str) -> dict:
    with open(CONFIG_DIR / name, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_regions() -> dict:
    return load_yaml("regions.yaml")


def load_rules() -> dict:
    return load_yaml("policy_rules.yaml")


def load_sources() -> list:
    data = load_yaml("policy_sources.yaml")
    return data.get("sources", [])


def rule_version() -> str:
    return str(load_rules().get("version", "0"))


def prompt_version() -> str:
    return str(load_rules().get("prompt_version", "v0"))


def llm_cost(prompt_tokens: int, completion_tokens: int) -> float:
    """按输入/输出分价估算单条费用（第四轮五：真实计费而非单一单价）。"""
    return (prompt_tokens / 1e6 * LLM_INPUT_PRICE_PER_1M +
            completion_tokens / 1e6 * LLM_OUTPUT_PRICE_PER_1M)


def normalize_title(title: str) -> str:
    """标准化标题用于去重比较：去空白、全角转半角、去书名号（含〈〉）、小写。"""
    if not title:
        return ""
    t = title.strip()
    out = []
    for ch in t:
        code = ord(ch)
        if code == 0x3000:
            ch = " "
        elif 0xFF01 <= code <= 0xFF5E:
            ch = chr(code - 0xFEE0)
        out.append(ch)
    t = "".join(out)
    t = re.sub(r"[《〈<》〉]", "", t)
    t = re.sub(r"\s+", "", t)
    t = re.sub(r"[（(]", "(", t)
    t = re.sub(r"[）)]", ")", t)
    return t.lower()


def normalize_doc_number(doc_number: str) -> str:
    """标准化文号：去空白、全角括号转半角、统一〔〕为[]、小写。"""
    if not doc_number:
        return ""
    t = normalize_title(doc_number)
    t = t.replace("〔", "[").replace("〕", "]").replace("｢", "[").replace("｣", "]")
    t = re.sub(r"\s+", "", t)
    return t.lower()
