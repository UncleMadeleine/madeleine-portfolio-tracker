"""跨进程文件锁: fcntl (Unix) / 字节范围锁 (Windows) 统一封装.

IBKR clientId 抢占 (``ibkr_client_ids``) 与 warm leader 选举
(``services.warm``) 用的是同一套非阻塞独占锁, 原先在两个模块各复制了一份
fcntl/msvcrt 兼容代码; 锁的生命周期都是「打开文件句柄 → 持有到进程退出」,
因此收敛到这里, 调用方只管 open/close。
"""

from __future__ import annotations

import os

try:  # pragma: no cover - Windows
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None
try:  # pragma: no cover - Unix/macOS
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - Unix/macOS
    _msvcrt = None


def try_lock(f) -> None:
    """对已打开文件加跨进程独占锁; 被占用时抛 OSError."""
    if _fcntl is not None:
        _fcntl.flock(f.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        return
    if _msvcrt is not None:  # pragma: no cover - Windows
        f.seek(0)
        _msvcrt.locking(f.fileno(), _msvcrt.LK_NBLCK, 1)


def unlock(f) -> None:
    """释放锁; 锁本身随进程退出也会自动释放, 这里只做显式清理."""
    try:
        if _fcntl is not None:
            _fcntl.flock(f.fileno(), _fcntl.LOCK_UN)
        elif _msvcrt is not None:  # pragma: no cover - Windows
            f.seek(0)
            _msvcrt.locking(f.fileno(), _msvcrt.LK_UNLCK, 1)
    except OSError:
        pass


def ensure_lockable_byte(f) -> None:
    """Windows 字节锁要求文件至少 1 字节; Unix 不需要."""
    if _msvcrt is None or _fcntl is not None:  # pragma: no cover - Windows
        return
    f.seek(0, os.SEEK_END)
    if f.tell() == 0:
        f.write(" ")
        f.flush()


def write_lock_info(f, text: str) -> None:
    """写入排障信息; fcntl 下先清空, Windows 下保留至少 1 字节锁位."""
    try:
        if _fcntl is not None:
            f.seek(0)
            f.truncate()
        f.seek(0)
        f.write(text)
        f.flush()
    except OSError:
        pass  # 诊断文本写失败不影响锁本身
