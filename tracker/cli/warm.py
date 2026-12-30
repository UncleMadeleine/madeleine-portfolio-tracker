"""warm 子命令: 主动预热/保温行情、汇率与财经日历缓存.

CLI 每次执行只按需回源; 需要常驻保温时用本子命令 (不依赖 Streamlit):

  tracker warm                         # 预热一次 (持仓+自选)
  tracker warm --symbols AAPL TSLA     # 额外代码也预热
  tracker warm --interval 300          # 常驻 (全机唯一; 已有时等待接管)
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from datetime import datetime

from ._common import _finish_with_error, _print_json


def _summary_text(result: dict) -> str:
    """人类可读的预热摘要."""
    lines = ["=== 缓存预热 ==="]
    q = result.get("quotes")
    if q is None:
        lines.append("行情: 跳过")
    elif q.get("skipped"):
        lines.append("行情: 无持仓/自选代码, 跳过")
    else:
        symbols = q.get("symbols") or []
        lines.append(f"行情: {q.get('ok', 0)}/{len(symbols)} 只成功")
        errors = q.get("errors") or {}
        if errors:
            lines.append(f"  失败 {len(errors)} 只:")
            for sym, msg in list(errors.items())[:5]:
                lines.append(f"    {sym}: {msg}")
            if len(errors) > 5:
                lines.append(f"    … 另有 {len(errors) - 5} 只")
    fx = result.get("fx")
    if fx:
        curs = ", ".join(fx.get("currencies") or []) or "—"
        lines.append(
            f"汇率: {fx.get('base', '')} → {curs} ({fx.get('ok', 0)} 组)"
        )
        missing = fx.get("missing") or []
        if missing:
            lines.append(f"  缺失: {', '.join(missing)}")
    elif q is not None and not q.get("skipped"):
        lines.append("汇率: 无需更新")
    hist = result.get("history")
    if hist is not None:
        if hist.get("skipped"):
            lines.append("K线: 无持仓, 跳过")
        else:
            total = len(hist.get("symbols") or [])
            lines.append(f"K线: {hist.get('ok', 0)}/{total} 只成功")
            hist_errors = hist.get("errors") or {}
            if hist_errors:
                for sym, msg in list(hist_errors.items())[:3]:
                    lines.append(f"    {sym}: {msg}")
    val = result.get("valuation")
    if val is not None:
        if val.get("skipped"):
            lines.append("估值: 无持仓股票, 跳过")
        else:
            total = len(val.get("symbols") or [])
            lines.append(f"估值: {val.get('ok', 0)}/{total} 只成功")
            val_errors = val.get("errors") or {}
            if val_errors:
                for sym, msg in list(val_errors.items())[:3]:
                    lines.append(f"    {sym}: {msg}")
    cal = result.get("calendar")
    if cal is None:
        lines.append("日历: 跳过")
    else:
        lines.append(
            f"日历: {cal.get('months', 0)} 个月窗口, "
            f"{cal.get('events', 0)} 个事件"
        )
        issues = cal.get("issues") or []
        if issues:
            lines.append(f"  注记: {'; '.join(issues[:3])}")
    lines.append(f"耗时: {float(result.get('elapsed_seconds') or 0):.2f}s")
    return "\n".join(lines)


def _warm_kwargs(args) -> dict:
    include_quotes = not getattr(args, "calendar_only", False)
    include_calendar = not getattr(args, "quotes_only", False)
    return {
        "include_quotes": include_quotes,
        # --calendar-only 跳过行情/K线/估值; --quotes-only 只跳过日历
        "include_history": include_quotes,
        "include_valuation": include_quotes,
        "include_calendar": include_calendar,
        "extra_symbols": tuple(getattr(args, "symbols", None) or ()),
        "refresh": bool(getattr(args, "refresh", False)),
    }


#: 单轮预热硬超时 (秒): 正常一轮 140-260s; 超时说明某个源调用挂死,
#: 直接退出进程交给 systemd restart, 避免保温线程无限期卡住且 systemd
#: 仍显示 active。可通过 env TRACKER_WARM_CYCLE_TIMEOUT 调整。
DEFAULT_WARM_CYCLE_TIMEOUT = 900.0


def _cycle_timeout_seconds() -> float:
    raw = os.environ.get("TRACKER_WARM_CYCLE_TIMEOUT", "")
    if raw.strip():
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return DEFAULT_WARM_CYCLE_TIMEOUT


def _run_cycle(fn, kwargs: dict, timeout: float, at: str):
    """在主线程执行一轮预热, 由看门狗线程在超时后强制退出进程.

    必须在主线程运行: ib_async 等 SDK 依赖线程局部 event loop, 放到
    ``with_timeout`` 创建的 worker 线程里会报
    ``There is no current event loop in thread '_runner'``, 导致 IBKR 整个源失效。
    看门狗只负责计时并 ``os._exit(1)`` 交给 systemd 重启。
    """
    done = threading.Event()
    timed_out = threading.Event()

    def _watchdog() -> None:
        if done.wait(timeout) or done.is_set():
            return
        timed_out.set()
        print(
            f"[{at}] ⚠ 预热超时 (>{timeout:g}s), 强制退出进程等待重启",
            flush=True,
        )
        sys.stderr.flush()
        if done.is_set():  # 打印期间主线程刚好完成: 不再误杀成功的一轮
            return
        os._exit(1)

    threading.Thread(target=_watchdog, name="warm-watchdog", daemon=True).start()
    try:
        result = fn(**kwargs)
    finally:
        done.set()
    if timed_out.is_set():
        raise TimeoutError("warm cycle timed out")
    return result


def _run_resident(args, kwargs: dict) -> None:
    """常驻保温: 启动先预热一次, 之后每 interval 秒检查一次.

    全机同时只允许一个常驻保温进程: 由 var/warm.lock 的 flock 选举。
    锁已被 Streamlit 或另一个 CLI 持有时不重复刷新, 而是原地等待其退出
    后接管 (systemd 服务不会因为 UI 先启动就退出/进入重启循环)。
    """
    from ..services import warm

    waiting = False
    while not warm.acquire_warm_leader("cli"):
        if not waiting:
            print(
                "已有共享保温进程在运行, 等待其退出后接管 (每 30s 重试)…",
                flush=True,
            )
            waiting = True
        time.sleep(30)

    interval = int(args.interval)
    cycle_timeout = _cycle_timeout_seconds()
    try:
        while True:
            at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            try:
                result = _run_cycle(warm.warm_once, kwargs, cycle_timeout, at)
            except TimeoutError:
                # 正常路径下看门狗已 os._exit; 这里仅兜底 os._exit 未终止的场景。
                print(
                    f"[{at}] ⚠ 预热超时 (>{cycle_timeout:g}s), "
                    "强制退出进程等待重启",
                    flush=True,
                )
                sys.stderr.flush()
                os._exit(1)
            except Exception as e:  # noqa: BLE001 - 常驻进程不因单轮失败退出
                result = {"error": f"{type(e).__name__}: {e}"}
                if args.json:
                    print(
                        json.dumps(
                            {"at": at, **result}, ensure_ascii=False, default=str
                        ),
                        flush=True,
                    )
                else:
                    print(f"[{at}] ⚠ 预热失败: {result['error']}", flush=True)
            else:
                if args.json:
                    print(
                        json.dumps(
                            {"at": at, **result}, ensure_ascii=False, default=str
                        ),
                        flush=True,
                    )
                else:
                    print(f"[{at}]", flush=True)
                    print(_summary_text(result), flush=True)
            try:
                time.sleep(interval)
            except KeyboardInterrupt:
                break
    finally:
        warm.release_warm_leader()


def cmd_warm(args) -> None:
    """预热/保温行情、汇率与财经日历缓存."""
    from ..services import warm

    kwargs = _warm_kwargs(args)
    if getattr(args, "interval", None):
        try:
            _run_resident(args, kwargs)
        except KeyboardInterrupt:
            if not args.json:
                print("\n已停止保温。")
        return

    try:
        result = warm.warm_once(**kwargs)
    except Exception as e:  # noqa: BLE001 - 终端给可读错误, 不裸 traceback
        _finish_with_error(f"缓存预热失败: {e}")
    if args.json:
        _print_json(result)
    else:
        print(_summary_text(result))
