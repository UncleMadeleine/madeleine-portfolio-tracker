"""IBKR clientId 跨进程分配 + Error 326 自动换槽测试."""

from __future__ import annotations

import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

import tracker.ibkr as ibkr_mod
import tracker.ibkr_client_ids as ids_mod


@pytest.fixture(autouse=True)
def _clean_client_ids():
    ids_mod.release()
    ibkr_mod.reset()
    yield
    ids_mod.release()
    ibkr_mod.reset()


def test_acquire_reuses_same_id_and_can_exclude(monkeypatch, tmp_path):
    monkeypatch.setenv("TRACKER_HOME", str(tmp_path))
    assert ids_mod.acquire(17) == 17
    assert ids_mod.current() == 17
    # 同进程重复调用幂等
    assert ids_mod.acquire(17) == 17
    # Gateway 报 326 时排除当前 id, 换下一个槽位
    assert ids_mod.acquire(17, exclude={17}) == 18
    assert ids_mod.current() == 18


def test_release_allows_slot_reuse(monkeypatch, tmp_path):
    monkeypatch.setenv("TRACKER_HOME", str(tmp_path))
    assert ids_mod.acquire(17) == 17
    ids_mod.release()
    assert ids_mod.current() is None
    assert ids_mod.acquire(17) == 17


def test_cross_process_gets_different_id(monkeypatch, tmp_path):
    """父进程占住 17 时, 子进程必须自动拿到 18."""
    monkeypatch.setenv("TRACKER_HOME", str(tmp_path))
    assert ids_mod.acquire(17) == 17

    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "TRACKER_HOME": str(tmp_path)}
    code = (
        "from tracker import ibkr_client_ids as m; "
        "print(m.acquire(17))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(root),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "18"


class _FakeEvent:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler):
        if handler in self.handlers:
            self.handlers.remove(handler)
        return self


class _FakeIB:
    seen: list[int] = []
    occupied: set[int] = {17}

    def __init__(self):
        self.errorEvent = _FakeEvent()
        self._connected = False
        self.RequestTimeout = None

    def connect(self, host, port, clientId, **kwargs):
        type(self).seen.append(int(clientId))
        if int(clientId) in type(self).occupied:
            for handler in list(self.errorEvent.handlers):
                handler(-1, 326, "client id already in use", None)
            raise TimeoutError()
        self._connected = True

    def isConnected(self):
        return self._connected

    def reqMarketDataType(self, _kind):
        pass

    def disconnect(self):
        self._connected = False


def test_get_client_retries_with_next_id_on_error_326(monkeypatch, tmp_path):
    """外部程序占着 17 时, _get_client 自动换 18 并成功连接."""
    monkeypatch.setenv("TRACKER_HOME", str(tmp_path))
    _FakeIB.seen = []
    fake_module = types.SimpleNamespace(IB=_FakeIB, StartupFetchNONE=0)
    monkeypatch.setattr(ibkr_mod, "_ib_module", lambda: fake_module)
    monkeypatch.setattr(ibkr_mod, "_client", None)
    monkeypatch.setattr(ibkr_mod, "_unavailable", None)

    ib = ibkr_mod._get_client(
        {
            "host": "127.0.0.1",
            "mode": "paper",
            "client_id": 17,
            "connect_timeout": 1,
            "market_data_type": 3,
        }
    )
    assert ib is not None
    assert _FakeIB.seen == [17, 18]
    assert ids_mod.current() == 18
