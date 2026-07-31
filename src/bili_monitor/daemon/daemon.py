from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from bili_monitor.api.client import BiliAPIClient
from bili_monitor.config import Settings
from bili_monitor.core.scheduler import Scheduler, request_reload
from bili_monitor.db.database import Database

logger = logging.getLogger("bili_monitor.daemon")

LEGACY_PID_FILE = Path("/tmp") / "bili_monitor.pid"

LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_KEEP = 3


def _data_dir() -> Path:
    """PID/日志与数据库放在同一数据目录，避免 /tmp 残留与跨目录误判。"""
    return Settings.get_instance().db_path.parent


def _pid_file() -> Path:
    return _data_dir() / "bili_monitor.pid"


def _log_file() -> Path:
    return _data_dir() / "bili_monitor.log"


def _rotate_log(log_path: Path) -> None:
    """启动时按大小轮转日志（bili_monitor.log → .1 → .2 → .3）。"""
    if not log_path.exists() or log_path.stat().st_size < LOG_MAX_BYTES:
        return
    for i in range(LOG_KEEP - 1, 0, -1):
        src = Path(f"{log_path}.{i}")
        dst = Path(f"{log_path}.{i + 1}")
        if src.exists():
            dst.unlink(missing_ok=True)
            src.rename(dst)
    Path(f"{log_path}.1").unlink(missing_ok=True)
    log_path.rename(Path(f"{log_path}.1"))


def _read_pid() -> Optional[int]:
    for path in (_pid_file(), LEGACY_PID_FILE):
        if not path.exists():
            continue
        try:
            return int(path.read_text().strip())
        except (ValueError, OSError):
            continue
    return None


def _write_pid(pid: int) -> None:
    _pid_file().write_text(str(pid))
    LEGACY_PID_FILE.unlink(missing_ok=True)


def _remove_pid() -> None:
    _pid_file().unlink(missing_ok=True)
    LEGACY_PID_FILE.unlink(missing_ok=True)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _is_running(pid: int) -> bool:
    """校验进程存活且确实属于 bili_monitor，防止 PID 复用导致误判。"""
    if not _alive(pid):
        return False
    cmdline = Path(f"/proc/{pid}/cmdline")
    if cmdline.exists():
        try:
            text = cmdline.read_text(errors="replace").replace("\0", " ")
        except OSError:
            return False
        return "bili_monitor" in text
    return True


class DaemonManager:
    def status(self) -> Optional[int]:
        pid = _read_pid()
        if pid and _is_running(pid):
            return pid
        return None

    def start(self) -> Optional[int]:
        if self.status():
            return None
        proc = subprocess.Popen(
            [sys.executable, "-m", "bili_monitor"],
            env={**os.environ, "BILI_DAEMON": "1"},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        _write_pid(proc.pid)
        logger.info("守护进程已启动 (PID: %d)", proc.pid)
        return proc.pid

    def stop(self) -> bool:
        pid = self.status()
        if not pid:
            return False
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            _remove_pid()
            return True
        for _ in range(20):
            time.sleep(0.1)
            if not _alive(pid):
                _remove_pid()
                return True
        logger.warning("守护进程 %d 未在 2s 内退出，发送 SIGKILL", pid)
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        for _ in range(10):
            time.sleep(0.1)
            if not _alive(pid):
                _remove_pid()
                return True
        logger.error("守护进程 %d 仍存活，PID 文件保留，请手动处理", pid)
        return False

    def reload(self) -> bool:
        pid = self.status()
        if not pid:
            return False
        os.kill(pid, signal.SIGUSR1)
        return True


def _handle_sigusr1(signum: int, frame) -> None:
    request_reload()


def _handle_sigterm(signum: int, frame) -> None:
    """优雅退出：KeyboardInterrupt 会让 asyncio 取消任务并执行清理。"""
    raise KeyboardInterrupt


def _run_daemon() -> None:
    log_path = _log_file()
    _rotate_log(log_path)
    log_fh = open(log_path, "a", buffering=1)
    sys.stdout = log_fh
    sys.stderr = log_fh

    logging.basicConfig(
        stream=log_fh,
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
    )

    signal.signal(signal.SIGUSR1, _handle_sigusr1)
    signal.signal(signal.SIGTERM, _handle_sigterm)

    loop = None
    try:
        import asyncio
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        main_task = loop.create_task(_daemon_main())
        try:
            loop.run_until_complete(main_task)
        except KeyboardInterrupt:
            main_task.cancel()
            try:
                loop.run_until_complete(main_task)
            except (asyncio.CancelledError, KeyboardInterrupt):
                pass
    finally:
        if loop:
            loop.close()
        log_fh.close()
        _remove_pid()


async def _daemon_main() -> None:
    cfg = Settings.get_instance()
    db = Database(cfg.db_path)
    await db.connect()
    api = BiliAPIClient.get_instance()
    await api.start()
    sched = Scheduler(db, api)
    try:
        await sched.run()
    finally:
        await api.close()
        await db.close()
