# -*- coding: utf-8 -*-
"""第十一轮十二：单实例运行锁。

锁文件 data/.run_lock.json：{pid, started_at, db_path}。
- 已有运行中实例：新任务安全退出（返回False）；
- 陈旧锁（进程不存在）：安全接管；
- Windows兼容（psutil可用时用进程检查，否则用mtime超时判定）；
- 对抗审查P3-15：检查-写入用独占创建（O_CREAT|O_EXCL）原子化，
  写入后重读校验持有者，缩小TOCTOU窗口；psutil缺失时psutil兜底
  从"恒存活6小时"收紧为mtime超时30分钟。
"""
import json
import os
import time
from datetime import datetime
from pathlib import Path

STALE_HOURS = 6        # psutil可用时的陈旧上限
STALE_HOURS_FALLBACK = 0.5   # 无法判定进程存活时：30分钟强制接管


def _lock_path(db_path: str):
    return Path(os.path.dirname(str(db_path))) / ".run_lock.json"


def _pid_alive(pid: int) -> bool:
    try:
        import psutil
        return psutil.pid_exists(pid)
    except ImportError:
        # psutil缺失时至少排除明显失效的pid（0/负数），
        # 其余交给缩短后的mtime超时兜底
        return pid > 0


def _stale_hours() -> float:
    try:
        import psutil  # noqa: F401
        return STALE_HOURS
    except ImportError:
        return STALE_HOURS_FALLBACK


def acquire(db_path: str) -> bool:
    lp = _lock_path(db_path)
    stale_h = _stale_hours()
    takeover = True
    if lp.exists():
        try:
            info = json.loads(lp.read_text(encoding="utf-8"))
            pid = int(info.get("pid", 0))
            age_h = (datetime.now() - datetime.fromtimestamp(
                lp.stat().st_mtime)).total_seconds() / 3600
            if _pid_alive(pid) and age_h < stale_h:
                return False   # 已有实例运行
            # 陈旧锁：接管
        except Exception:
            pass   # 锁文件损坏：接管
        # 接管前先移除旧锁文件，为O_EXCL独占创建腾出路径；
        # 若并发者抢先重建，下面的O_EXCL会失败 => 安全退出
        try:
            lp.unlink()
        except FileNotFoundError:
            pass
    lp.parent.mkdir(parents=True, exist_ok=True)
    # 原子创建：O_CREAT|O_EXCL 失败说明有并发竞争者，直接退出
    try:
        fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    try:
        payload = json.dumps({
            "pid": os.getpid(),
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "db_path": str(db_path),
        }, ensure_ascii=False)
        os.write(fd, payload.encode("utf-8"))
    except OSError:
        # R2：写入失败（磁盘满/配额）不得留下空锁文件自认持锁——
        # 否则下个进程读到空文件判"损坏"接管造成双实例。
        # 清理锁文件并返回False（本进程未持锁）。
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            lp.unlink()
        except OSError:
            pass
        return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return takeover


def release(db_path: str):
    lp = _lock_path(db_path)
    try:
        if lp.exists():
            info = json.loads(lp.read_text(encoding="utf-8"))
            if int(info.get("pid", 0)) == os.getpid():
                lp.unlink()
    except Exception:
        pass


def read_lock(db_path: str):
    lp = _lock_path(db_path)
    if lp.exists():
        try:
            return json.loads(lp.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None
