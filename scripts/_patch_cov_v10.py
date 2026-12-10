# -*- coding: utf-8 -*-
"""第十轮三：coverage改two_run_usable+stable_7d。"""
import ast

src = open("src/cli.py", encoding="utf-8").read()
old = '''        "6b_stable_usable_regions": {"n": len(stable_usable),
                                     "list": name_list(stable_usable),
                                     "sources": sorted(stable_usable_sources),
                                     "note": "来源级：enabled+verified/trial+连续两批成功"},'''
new = '''        "6b_two_run_usable_regions": {"n": len(stable_usable),
                                      "list": name_list(stable_usable),
                                      "source_keys": [],
                                      "note": "来源级两轮连续可用（短期，非长期稳定）"},
        "6c_stable_7d_regions": {},'''
assert old in src
src = src.replace(old, new)

old2 = '''    configured_unc = reg_ids - enabled'''
new2 = '''    # 第十轮三：stable_7d——同一来源>=3成功批次且首尾跨度>=7天
    key_by_dbid = {v: k for k, v in key_to_dbid.items()}
    stable_7d_sources = []
    src_ok_batches = {}
    for r in conn.execute(
            "SELECT source_id, batch_id, items_found, failure_reason FROM crawl_logs "
            "WHERE source_id IS NOT NULL ORDER BY batch_id"):
        sid = r["source_id"]
        if (r["items_found"] or 0) > 0 and not (r["failure_reason"] or ""):
            src_ok_batches.setdefault(sid, []).append(r["batch_id"])
    btime = {r["batch_id"]: r["started_at"] for r in conn.execute(
        "SELECT batch_id, started_at FROM crawl_batches")}
    for sid, bids in src_ok_batches.items():
        if len(bids) < 3:
            continue
        t_first, t_last = btime.get(bids[0], ""), btime.get(bids[-1], "")
        try:
            from datetime import datetime as _dtc
            span = (_dtc.strptime(t_last, "%Y-%m-%d %H:%M:%S")
                    - _dtc.strptime(t_first, "%Y-%m-%d %H:%M:%S")).days
        except Exception:
            span = 0
        if span >= 7:
            stable_7d_sources.append(sid)
    stable_7d_regions = {src_region.get(sid) for sid in stable_7d_sources
                         if src_usable.get(sid)}
    stable_7d_block = ({"n": len(stable_7d_regions), "list": name_list(stable_7d_regions),
                        "source_keys": sorted(key_by_dbid.get(s, str(s))
                                              for s in stable_7d_sources)}
                       if stable_7d_sources else
                       {"n": 0, "list": [],
                        "note": "尚无足够观察期：需同一来源>=3个成功批次且跨度>=7天"
                                "（当前全部批次在当日完成，长期稳定性未验证）"})
    configured_unc = reg_ids - enabled'''
assert old2 in src
src = src.replace(old2, new2)

# stats dict中注入stable_7d_block与two_run source_keys
old3 = '''        "6b_two_run_usable_regions": {"n": len(stable_usable),
                                      "list": name_list(stable_usable),
                                      "source_keys": [],
                                      "note": "来源级两轮连续可用（短期，非长期稳定）"},
        "6c_stable_7d_regions": {},'''
new3 = '''        "6b_two_run_usable_regions": {"n": len(stable_usable),
                                      "list": name_list(stable_usable),
                                      "source_keys": sorted(
                                          key_by_dbid.get(sid, str(sid))
                                          for sid in stable_usable_sources),
                                      "note": "来源级两轮连续可用（短期，非长期稳定）"},
        "6c_stable_7d_regions": stable_7d_block,'''
assert old3 in src
src = src.replace(old3, new3)
open("src/cli.py", "w", encoding="utf-8").write(src)
ast.parse(open("src/cli.py", encoding="utf-8").read())
print("coverage v10完成")
