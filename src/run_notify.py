# -*- coding: utf-8 -*-
"""通知命令行入口。

用法：
  python -m src.run_notify --dry-run                     生成今日卡片JSON预览，不联网
  python -m src.run_notify --date 2026-10-23 --dry-run   生成指定日期卡片
  python -m src.run_notify --smoke-test --mock           模拟HTTP冒烟测试（不联网）
  python -m src.run_notify --smoke-test                  真实冒烟测试（需配置凭据）
  python -m src.run_notify --send --mock                 模拟HTTP全流程通知（不联网）
  python -m src.run_notify --send                        真实发送（需凭据+明确授权）

纪律：
- 默认不发送任何真实消息：不带 --send/--smoke-test 时只打印不联网；
- 真实发送需要 config/feishu_targets.local.yaml 或环境变量中的本项目专用凭据；
- 密钥与完整接收人ID绝不打印（只打印短指纹）；
- 退出码：0 成功/无事可做；1 有发送失败；2 配置/用法错误。
"""
from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import notify_policy
from src.feishu import cards as card_builder
from src.feishu.client import FeishuError, MockTransport, fetch_tenant_token, send_message
from src.feishu.targets import TargetConfigError, load_settings
from src.notify_policy import (_ro_conn, load_notify_config, plan_cards,
                               select_daily, NotificationState)


def _today() -> str:
    return datetime.date.today().strftime("%Y-%m-%d")


def _db_path(cfg: dict) -> Path:
    import os
    default = Path(__file__).resolve().parent.parent / "data" / "policies_live.db"
    p = Path(os.environ.get("POLICY_DB_PATH") or cfg.get("db_path") or default)
    if not p.exists():
        print(f"[notify] 政策数据库不存在: {p}", file=sys.stderr)
        raise SystemExit(2)
    return p


def _site_base_url(cfg: dict) -> str:
    return str(cfg.get("site_base_url") or "").strip().rstrip("/")


def _limits(cfg: dict) -> dict:
    return dict(cfg.get("card_limits") or {})


def cmd_dry_run(args) -> int:
    cfg = load_notify_config()
    date = args.date or _today()
    conn = _ro_conn(_db_path(cfg))
    state = NotificationState(
        Path(cfg.get("state_db") or notify_policy.STATE_DB_DEFAULT))
    try:
        target_id = args.target or "default"
        planned, data = plan_cards(conn, date, target_id, state,
                                   site_base_url=_site_base_url(cfg),
                                   limits=_limits(cfg))
        s = data["summary"]
        print(f"[dry-run] 日期={date} 目标={target_id}（不联网，不记账）")
        print(f"[dry-run] 新增A={s['new_a']} B={s['new_b']} 待确认={s['new_pending']} "
              f"失败来源={s['failed_sources']} 需人工={s['need_human']}")
        print(f"[dry-run] 待发卡片 {len(planned)} 张：")
        for pc in planned:
            print(f"  - {pc.describe()}")
            if args.verbose:
                print(json.dumps(pc.card, ensure_ascii=False, indent=1))
        if not args.verbose and planned:
            print("[dry-run] 加 --verbose 查看完整卡片JSON")
    finally:
        state.close()
        conn.close()
    return 0


def cmd_smoke_test(args) -> int:
    if args.mock:
        # mock冒烟测试无需任何真实凭据：本地配置存在则用之，否则内置演示目标
        try:
            settings_obj = load_settings(require_credentials=False)
            source = "config/feishu_targets.local.yaml"
        except TargetConfigError:
            settings_obj = _mock_settings()
            source = "内置mock目标（未找到本地配置）"
        transport = MockTransport()
        print(f"[smoke][mock] 目标来源: {source}")
        print(f"[smoke][mock] 配置摘要: {settings_obj.fingerprint_summary()}")
        for t in settings_obj.targets:
            if args.target and t.id != args.target:
                continue
            resp = send_message(transport, "mock-token", t.receive_id_type,
                                t.receive_id,
                                card_builder.encode_content(
                                    card_builder.build_smoke_test_card()))
            print(f"[smoke][mock][{t.id}] 模拟发送成功 message_id={resp.message_id}")
        return 0

    try:
        settings_obj = load_settings()
    except TargetConfigError as e:
        print(f"[config] {e}", file=sys.stderr)
        return 2
    import requests
    session = requests.Session()
    exit_code = 0
    try:
        token = fetch_tenant_token(session, settings_obj.app_id,
                                   settings_obj.app_secret)
        for t in settings_obj.targets:
            if args.target and t.id != args.target:
                continue
            resp = send_message(session, token, t.receive_id_type, t.receive_id,
                                card_builder.encode_content(
                                    card_builder.build_smoke_test_card()))
            print(f"[smoke][{t.id}] sent message_id={resp.message_id}")
    except FeishuError as e:
        print(f"[smoke] FAILED: {e}", file=sys.stderr)
        exit_code = 1
    return exit_code


def _mock_settings():
    """无本地凭据时的内置mock目标（仅 --mock 模式使用，不联网）。"""
    from src.feishu.targets import Settings, Target
    return Settings(app_id="cli_mock_app", app_secret="mock_secret",
                    targets=(Target(id="mock-group", name="模拟群",
                                    receive_id_type="chat_id",
                                    receive_id="oc_mock_smoke_test"),))


def cmd_send(args) -> int:
    cfg = load_notify_config()
    if args.mock:
        try:
            settings_obj = load_settings(require_credentials=False)
        except TargetConfigError:
            settings_obj = _mock_settings()
    else:
        try:
            settings_obj = load_settings()
        except TargetConfigError as e:
            print(f"[config] {e}", file=sys.stderr)
            return 2
    date = args.date or _today()
    conn = _ro_conn(_db_path(cfg))
    state = NotificationState(
        Path(cfg.get("state_db") or notify_policy.STATE_DB_DEFAULT))
    try:
        print(f"[notify] {'MOCK' if args.mock else 'REAL'} 发送 date={date} "
              f"配置摘要: {settings_obj.fingerprint_summary()}")
        code = notify_policy.send_daily(
            conn, date, settings_obj, mock=args.mock, target_filter=args.target or "",
            state=state, site_base_url=_site_base_url(cfg), limits=_limits(cfg))
        print(f"[notify] 状态库统计: {state.stats()}")
        return code
    finally:
        state.close()
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="中国AI产业政策监控系统 · 飞书通知")
    ap.add_argument("--dry-run", action="store_true",
                    help="生成卡片JSON并预览，不联网不记账")
    ap.add_argument("--smoke-test", action="store_true",
                    help="发送冒烟测试卡片（配合--mock不联网）")
    ap.add_argument("--send", action="store_true",
                    help="发送当日通知（真实发送需本项目专用凭据）")
    ap.add_argument("--mock", action="store_true",
                    help="使用模拟HTTP传输，不访问网络")
    ap.add_argument("--date", default=None, help="指定日期 YYYY-MM-DD（默认今天）")
    ap.add_argument("--target", default=None, help="仅发送到指定target id")
    ap.add_argument("--verbose", action="store_true", help="dry-run打印完整卡片JSON")
    args = ap.parse_args()

    if args.smoke_test:
        return cmd_smoke_test(args)
    if args.dry_run:
        return cmd_dry_run(args)
    if args.send:
        return cmd_send(args)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
