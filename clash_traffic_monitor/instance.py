"""单实例锁与唤起已有实例：采集器 / 菜单栏应用使用。"""
from __future__ import annotations

import os
import signal
from pathlib import Path

APP_LOCK_NAME = "app.lock"
COLLECTOR_LOCK_NAME = "collector.lock"

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:  # Windows
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None  # type: ignore[assignment]


class SingleInstanceLock:
    """基于数据目录锁文件的单实例锁；进程退出时由操作系统自动释放。"""

    def __init__(self, data_dir: str | Path, name: str = APP_LOCK_NAME):
        self.path = Path(data_dir).expanduser() / name
        self._fd: int | None = None

    def acquire(self) -> bool:
        """尝试非阻塞获取锁；成功时把当前进程号写入锁文件。"""
        if self._fd is not None:
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            return False
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            elif msvcrt is not None:  # pragma: no cover - Windows
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(fd)
            return False
        try:
            os.ftruncate(fd, 0)
            os.write(fd, str(os.getpid()).encode("ascii"))
        except OSError:
            pass
        self._fd = fd
        return True

    def holder_pid(self) -> int | None:
        """读取当前持锁进程号（锁被持有时有效）。"""
        try:
            text = self.path.read_text(encoding="ascii").strip()
        except OSError:
            return None
        if not text.isdigit():
            return None
        pid = int(text)
        return pid if pid > 0 else None

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
            elif msvcrt is not None:  # pragma: no cover - Windows
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        finally:
            os.close(fd)


def notify_show_request(pid: int | None) -> bool:
    """向已运行的实例发送 SIGUSR1，请求其弹出看板窗口。"""
    if not pid or pid <= 0 or pid == os.getpid():
        return False
    sig = getattr(signal, "SIGUSR1", None)
    if sig is None:  # pragma: no cover - Windows
        return False
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    return True
