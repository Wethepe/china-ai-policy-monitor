# -*- coding: utf-8 -*-
"""飞书投递目标配置（本项目独立实现）。

真实配置文件：config/feishu_targets.local.yaml（已加入 .gitignore，绝不提交）；
模板示例：config/feishu_targets.example.yaml（占位符，无真实凭据）。

环境变量优先：FEISHU_APP_ID / FEISHU_APP_SECRET 覆盖文件中的值。
receive_id 只以短指纹形式出现在日志/报表中，绝不打印完整ID。
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_TARGETS_PATH = ROOT / "config" / "feishu_targets.local.yaml"
EXAMPLE_TARGETS_PATH = ROOT / "config" / "feishu_targets.example.yaml"
ALLOWED_RECEIVE_ID_TYPES = frozenset({"chat_id", "open_id", "user_id", "union_id", "email"})


class TargetConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Target:
    id: str
    name: str
    receive_id_type: str
    receive_id: str

    @property
    def fingerprint(self) -> str:
        serialized = f"{self.receive_id_type}:{self.receive_id}"
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class Settings:
    app_id: str
    app_secret: str
    targets: tuple

    def fingerprint_summary(self) -> str:
        """安全摘要：app_id前6位 + 每个目标的id/名称/接收者指纹。"""
        lines = [f"app_id={self.app_id[:6]}***"]
        for t in self.targets:
            lines.append(f"target {t.id}({t.name}) receive_fp={t.fingerprint}")
        return "; ".join(lines)


def load_settings(path: Optional[Path] = None, *,
                  require_credentials: bool = True) -> Settings:
    """加载目标配置。require_credentials=False 时允许无凭据（用于mock/演示）。"""
    import yaml

    p = Path(path) if path else DEFAULT_TARGETS_PATH
    if not p.exists():
        hint = (f"未找到 {p.name}。请复制 {EXAMPLE_TARGETS_PATH.name} 为本地配置并填入"
                f"本项目专用凭据（该文件已被 .gitignore 排除）。")
        raise TargetConfigError(f"目标配置文件不存在: {p}\n{hint}")
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise TargetConfigError(f"{p.name} YAML解析失败: {e}") from e

    app_id = os.environ.get("FEISHU_APP_ID") or str(data.get("app_id") or "").strip()
    app_secret = os.environ.get("FEISHU_APP_SECRET") or str(
        data.get("app_secret") or "").strip()
    if require_credentials and (not app_id or not app_secret):
        raise TargetConfigError(
            f"app_id/app_secret 缺失（{p.name} 或环境变量 FEISHU_APP_ID/FEISHU_APP_SECRET）")

    targets = []
    seen = set()
    for i, t in enumerate(data.get("targets") or []):
        tid = str(t.get("id") or "").strip()
        if not tid:
            raise TargetConfigError(f"target[{i}] 缺少 id")
        if tid in seen:
            raise TargetConfigError(f"target id 重复: {tid}")
        seen.add(tid)
        rid_type = str(t.get("receive_id_type") or "").strip()
        if rid_type not in ALLOWED_RECEIVE_ID_TYPES:
            raise TargetConfigError(
                f"target {tid}: receive_id_type 必须是 {sorted(ALLOWED_RECEIVE_ID_TYPES)}")
        rid = str(t.get("receive_id") or "").strip()
        if not rid:
            raise TargetConfigError(f"target {tid}: receive_id 为空")
        targets.append(Target(id=tid, name=str(t.get("name") or tid),
                              receive_id_type=rid_type, receive_id=rid))
    if not targets:
        raise TargetConfigError(f"{p.name} 中未定义任何 target")
    return Settings(app_id=app_id, app_secret=app_secret, targets=tuple(targets))
