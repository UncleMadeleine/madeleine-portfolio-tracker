"""IBKR clientId 的跨进程分配.

IB Gateway 对同一 clientId 只允许一条连接。warm 常驻进程、Streamlit 前端和
临时 CLI 同时取数时，如果都使用 ``ibkr.json`` 里固定的 ``client_id``，后到者
会收到 Error 326 并被迫回退到低优先级数据源。

本模块以 ``ibkr.json`` 的 ``client_id`` 为起点，在 ``var/ibkr-client-<id>.lock``
上按槽位抢占 ``flock``：抢到哪个槽位，本进程就使用哪个 clientId。文件锁随
进程退出自动释放，不需要维护 PID 注册表，也不会留下「僵尸占位」。

约定:
- 同一进程重复调用返回同一个 id (ib_async 连接本身也是进程内复用)。
- 显式 ``exclude`` 用于连接时发现该 id 被其它程序占用 (Error 326) 后换槽。
- 槽位全部被占时退回配置值，让上层按原有错误路径降级，而不是直接抛异常。
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

try:  # pragma: no cover - Windows
    import fcntl as _fcntl
except ImportError:
    _fcntl = None
try:  # pragma: no cover - Unix/macOS
    import msvcrt as _msvcrt
except ImportError:
    _msvcrt = None

#: 从配置 client_id 起向后尝试的槽位数。Gateway 合法范围是 0-999;
#: 这里只用 1-999 (0 常被 TWS 自身占用)。
SLOT_SPAN = 32
_MAX_CLIENT_ID = 999

_lock = threading.Lock()
_held_id: int | None = None
_held_file = None


def _slot_path(client_id: int) -> Path:
    from .paths import var_dir

    return var_dir() / f"ibkr-client-{int(client_id)}.lock"


def _candidates(base: int) -> list[int]:
    """候选 clientId: base, base+1, ... 到 999 后从 1 继续."""
    try:
        start = int(base)
    except (TypeError, ValueError):
        start = 17
    if not 1 <= start <= _MAX_CLIENT_ID:
        start = 17
    out: list[int] = []
    cid = start
    while len(out) < SLOT_SPAN:
        if cid > _MAX_CLIENT_ID:
            cid = 1
        if cid not in out:
            out.append(cid)
        cid += 1
    return out


def _lock_file_nonblocking(f) -> None:
    if _fcntl is not None:
        _fcntl.flock(f.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        return
    if _msvcrt is not None:  # pragma: no cover - Windows
        f.seek(0)
        _msvcrt.locking(f.fileno(), _msvcrt.LK_NBLCK, 1)


def _unlock_file(f) -> None:
    try:
        if _fcntl is not None:
            _fcntl.flock(f.fileno(), _fcntl.LOCK_UN)
        elif _msvcrt is not None:  # pragma: no cover - Windows
            _msvcrt.locking(f.fileno(), _msvcrt.LK_UNLCK, 1)
    except OSError:
        pass


def _ensure_lockable_byte(f) -> None:
    """Windows 字节锁要求文件至少 1 字节; Unix 不需要."""
    if _msvcrt is None or _fcntl is not None:  # pragma: no cover - Windows
        return
    f.seek(0, os.SEEK_END)
    if f.tell() == 0:
        f.write(" ")
        f.flush()


def _release_locked() -> None:
    global _held_id, _held_file
    f, _held_file = _held_file, None
    _held_id = None
    if f is None:
        return
    _unlock_file(f)
    try:
        f.close()
    except OSError:
        pass


def acquire(base: int = 17, *, exclude=()) -> int:
    """为当前进程独占一个 clientId; 已持有时直接复用.

    ``exclude`` 中的 id 会被跳过 (例如 Gateway 报 Error 326 后换槽)。
    """
    global _held_id, _held_file

    skip = {int(x) for x in exclude or ()}
    with _lock:
        if _held_id is not None and _held_id not in skip:
            return _held_id
        if _held_id is not None:
            _release_locked()

        for cid in _candidates(base):
            if cid in skip:
                continue
            try:
                path = _slot_path(cid)
                path.parent.mkdir(parents=True, exist_ok=True)
                f = open(path, "a+", encoding="utf-8")
            except OSError:
                continue
            try:
                _ensure_lockable_byte(f)
                _lock_file_nonblocking(f)
            except OSError:
                f.close()
                continue
            # 写入 PID 仅用于排障; 锁本身随 fd 生命周期释放。
            try:
                if _fcntl is not None:
                    f.seek(0)
                    f.truncate()
                f.seek(0)
                f.write(f"{os.getpid()}\n")
                f.flush()
            except OSError:
                pass
            _held_id = cid
            _held_file = f
            return cid

    # 所有槽位都被占 (正常不会发生): 回退配置值, 让上层按原错误降级。
    candidates = _candidates(base)
    return next((cid for cid in candidates if cid not in skip), candidates[0])


def release(client_id: int | None = None) -> None:
    """释放当前进程占用的槽位; 指定 id 时只释放匹配的槽位."""
    global _held_id
    with _lock:
        if client_id is not None and _held_id != int(client_id):
            return
        _release_locked()


def current() -> int | None:
    """当前进程已占用的 clientId (未占用返回 None)."""
    return _held_id
