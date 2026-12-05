"""with_timeout 参数求值语义的回归测试.

背景: 曾以为 `with_timeout(fn, timeout, slow_arg())` 会把参数求值算进超时预算,
并据此做过无效改动。实际 `with_timeout(fn, timeout, *args)` 的实参在调用它
之前就已在主线程求值完毕, daemon 线程只执行已解析的可调用对象。本测试锁定
该语义 (历史/汇率等取数路径依赖它把慢速参数置于计时区外)。
"""

from __future__ import annotations

import time

import pytest

from tracker.util import with_timeout


def test_args_are_evaluated_outside_the_timeout_budget():
    """慢速参数求值不计入超时: 3s 求值 + 0.1s 超时必须成功返回."""

    def slow_arg():
        time.sleep(3.0)
        return "evaluated"

    def fn(x):
        return f"got:{x}"

    t0 = time.time()
    result = with_timeout(fn, 0.1, slow_arg())
    elapsed = time.time() - t0

    assert result == "got:evaluated"
    # 若参数求值在计时区内, 0.1s 就会抛 TimeoutError; 实测走满了 3s
    assert elapsed > 2.5


def test_timeout_still_fires_when_the_call_itself_is_slow():
    """反向验证: 慢在 fn 内部时超时仍然生效 (排除上面的测试是假阳性)."""

    def slow_fn():
        time.sleep(5.0)
        return "too_late"

    t0 = time.time()
    with pytest.raises(Exception):
        with_timeout(slow_fn, 0.1)
    assert time.time() - t0 < 2.0


def test_prune_ttl_cache_removes_expired_and_oldest():
    from tracker.util import prune_ttl_cache

    cache = {"old": (100.0, "a"), "mid": (900.0, "b"), "new": (950.0, "c")}
    prune_ttl_cache(cache, ttl=200.0, now=1000.0)
    assert set(cache) == {"mid", "new"}

    prune_ttl_cache(cache, ttl=10000.0, now=1000.0, maxsize=1)
    assert set(cache) == {"new"}


def test_prune_ttl_cache_supports_timestamp_at_other_index():
    from tracker.util import prune_ttl_cache

    cache = {"x": (1.5, 100.0), "y": (2.5, 990.0)}
    prune_ttl_cache(cache, ttl=100.0, now=1000.0, ts_index=1)
    assert set(cache) == {"y"}


def test_with_timeout_rejects_when_lingering_workers_hit_cap(monkeypatch):
    """上游永久挂起时线程不会被无限创建: 达到上限后快速失败."""
    import threading

    import tracker.util as util

    gate = threading.Event()
    finished: list[int] = []

    def hung():
        gate.wait(5)
        finished.append(1)
        return 1

    with util._timeout_threads_lock:
        baseline = util._timeout_threads
    monkeypatch.setattr(util, "TIMEOUT_THREADS_MAX", baseline + 2)

    for _ in range(2):
        with pytest.raises(Exception):
            util.with_timeout(hung, 0.01)

    with pytest.raises(TimeoutError, match="上限"):
        util.with_timeout(lambda: 1, 1.0)

    gate.set()
    deadline = time.time() + 2.0
    while time.time() < deadline and len(finished) < 2:
        time.sleep(0.01)
    assert len(finished) == 2
