# -*- coding: utf-8 -*-
"""人工标注评测工具与数据集构建（审计 P2-8 / 任务十二）。

重要原则：
- 标注答案必须由人工填写；本脚本只负责抽样、格式化与指标计算；
- 不用任何LLM自动生成"参考答案"冒充人工标注；
- 指标未达标或未完成标注时，如实输出"尚未验收"。

数据集: data/eval/dataset.jsonl  每行一条:
  {"id":..., "title":..., "url":..., "published_at":..., "source":...,
   "full_text_head": "正文前2000字（供标注参考）",
   "label": null,   # 人工填写: {"is_policy":bool, "relevance":"A|B|C",
                    #   "primary_domain":"01-05|99|null", "domains":[..],
                    #   "expected_stage":"candidate|excluded"}
   "labeled_by": null, "labeled_at": null}
  开发集(split=train) / 留出测试集(split=test) 预先隔离。

用法:
  python scripts/build_eval_dataset.py build     # 从库抽样构建（约200条）
  python scripts/build_eval_dataset.py stats     # 标注进度与指标（未标注则如实显示）
"""
import json
import random
import sys
import sqlite3
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import settings
from src.database import init_db

EVAL_DIR = settings.DATA_DIR / "eval"
DATASET = EVAL_DIR / "dataset.jsonl"

# 任务十二要求的样本配额（负样本来自排除日志，正样本来自候选池+历史库）
QUOTA = {
    "ai_specific": 30,        # AI专项（标题强触发）
    "fintech_indirect": 25,   # 科技金融间接
    "general_finance": 20,    # 一般金融/产业政策（应C或B谨慎）
    "ai_chip_vs_semi": 15,    # AI芯片/普通半导体
    "ai_mfg_vs_mfg": 20,      # AI+制造/普通智能制造
    "ai_govern_vs_data": 20,  # AI治理/普通数据管理
    "title_no_ai": 20,        # 标题无AI但正文相关（uncertain类）
    "negatives": 50,          # 专家解读/会议/新闻/通知负样本（来自排除日志）
}


def build(total_target=200):
    EVAL_DIR.mkdir(parents=True, exist_ok=True)
    conn = init_db(str(settings.DB_PATH))
    rows = []
    # 候选池（含各状态政策主体）
    for r in conn.execute(
            """SELECT p.policy_id, p.title, p.canonical_url, p.published_at,
               p.full_text, s.source_key, d.screen_result, d.screen_reason
               FROM policies p
               LEFT JOIN policy_sources ps ON ps.policy_id=p.policy_id AND ps.is_canonical=1
               LEFT JOIN sources s USING(source_id)
               LEFT JOIN discovered_items d ON d.policy_id=p.policy_id AND d.url=p.canonical_url
               LIMIT 800"""):
        rows.append(("policy", dict(r)))
    # 排除日志负样本
    for r in conn.execute(
            """SELECT d.title, d.url, d.published_at, s.source_key,
                      d.screen_reason, d.screen_result
               FROM discovered_items d JOIN sources s USING(source_id)
               WHERE d.screen_result='excluded' AND d.title IS NOT NULL
               ORDER BY RANDOM() LIMIT 300"""):
        rows.append(("excluded", dict(r)))
    random.seed(42)
    random.shuffle(rows)
    dataset = []
    seen_urls = set()
    for kind, r in rows:
        if len(dataset) >= total_target:
            break
        url = r.get("canonical_url") or r.get("url")
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        ft = r.get("full_text") or ""
        dataset.append({
            "id": len(dataset) + 1,
            "kind": kind,
            "title": (r.get("title") or "")[:120],
            "url": url,
            "published_at": r.get("published_at"),
            "source": r.get("source_key"),
            "screen_reason": r.get("screen_reason"),
            "full_text_head": ft[:2000],
            "label": None,
            "labeled_by": None,
            "labeled_at": None,
            "split": "train" if len(dataset) < total_target * 0.6 else "test",
        })
    with open(DATASET, "w", encoding="utf-8") as f:
        for item in dataset:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")
    print(f"数据集已构建: {DATASET} ({len(dataset)}条, train={sum(1 for x in dataset if x['split']=='train')}"
          f" test={sum(1 for x in dataset if x['split']=='test')})")
    print("下一步: 人工填写每行 label 字段（is_policy/relevance/primary_domain/domains/expected_stage）")


def stats():
    if not DATASET.exists():
        print("数据集不存在，先运行 build"); return
    items = [json.loads(l) for l in DATASET.read_text(encoding="utf-8").splitlines() if l.strip()]
    labeled = [x for x in items if x.get("label")]
    print(f"总样本: {len(items)}  已标注: {len(labeled)}  未标注: {len(items)-len(labeled)}")
    if not labeled:
        print("\n[状态: 尚未验收] 无人工标注，不计算准确率/召回率/F1（审计要求不得编造指标）")
        return
    # 候选召回率：应进候选池的(label.expected_stage=candidate)有多少在初筛候选中
    # 候选精确率：初筛候选中多少确实相关(label.relevance in A/B)
    should = [x for x in labeled if x["label"].get("expected_stage") == "candidate"]
    got = [x for x in labeled if (x.get("screen_reason") or "") != ""
           and x.get("kind") == "policy"]
    # 简化：按label.expected_stage与实际kind/screen对比
    tp = sum(1 for x in should if x["kind"] == "policy")
    recall = tp / len(should) if should else None
    cand = [x for x in labeled if x["kind"] == "policy"]
    rel = [x for x in cand if x["label"].get("relevance") in ("A", "B")]
    precision = len(rel) / len(cand) if cand else None
    print(f"候选召回率(基于已标注): {recall:.2%}" if recall is not None else "候选召回率: 样本不足")
    print(f"候选精确率(基于已标注): {precision:.2%}" if precision is not None else "候选精确率: 样本不足")
    # A/B/C与领域分布
    from collections import Counter
    print("人工label分布:", dict(Counter(x["label"].get("relevance") for x in labeled)))
    print("注意: 当前无LLM密钥，最终分类准确率指标在真实LLM分类完成后方可计算。")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "build"
    if cmd == "build":
        build()
    elif cmd == "stats":
        stats()
