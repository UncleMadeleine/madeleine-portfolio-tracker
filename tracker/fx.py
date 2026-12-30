"""汇率获取: CFETS(akshare) 优先, yfinance 货币对兜底."""

from __future__ import annotations

import math
import threading
import time
from datetime import date, timedelta

from . import health
from . import yahoo_data
from .deps import akshare as _ak
from .symbols import is_currency_code, valuation_currency
from .util import finite_float as _finite
from .util import normalize_dates
from .util import prune_ttl_cache
from .util import with_timeout

_PAIR_TTL = 600
_pair_cache: dict[str, tuple[float, float]] = {}
#: Yahoo 汇率对失败后的短负缓存: 断网/限流时避免同一轮每个币种反复等 8s 超时。
_PAIR_FAIL_TTL = 60.0
_pair_fail_until: dict[str, float] = {}
# 缓存清理会遍历 dict; 汇率取数在页面/保温线程并发执行, 用锁避免
# "dictionary changed size during iteration"。
_cache_lock = threading.Lock()

#: CFETS 即期汇率进程内 TTL: 组合估值用 15 分钟前的汇率足够; 保温进程
#: 每 5 分钟一轮, 命中进程缓存时只刷新磁盘时间戳, 不再每轮打一次 ~6s 的
#: CFETS 请求 (实际回源约 15 分钟一次)。
_CFETS_TTL = 900
_CFETS_FAIL_TTL = 60.0
_CFETS_TIMEOUT = 8.0
# Yahoo 货币对硬超时: yfinance 偶发内部重试, TCP 半开时可挂到分钟级。
# 汇率在首屏/对比折算的关键路径上, 不能无限等一个可降级的源。
_YAHOO_FX_TIMEOUT = 8.0
_cfets_cache: tuple[float, dict[str, float]] = (0.0, {})
#: CFETS 请求失败后的短暂冷却: 否则一次断网会让 get_fx_rates 对每个币种
#: 各等 8s 超时 (且每次 rerun 重复), 而实际早已降级到 Yahoo。
_cfets_fail_until = 0.0

# 历史汇率 (比例线汇率调整用): 6 小时进程内缓存, 键含起止日期
_FX_HIST_TTL = 6 * 3600
_fx_hist_cache: dict[tuple[str, str, str, str], tuple[float, object]] = {}


def _mark_pair_fail(pair: str, now: float) -> None:
    with _cache_lock:
        _pair_fail_until[pair] = now + _PAIR_FAIL_TTL
        if len(_pair_fail_until) > 256:
            expired = [k for k, until in _pair_fail_until.items() if until <= now]
            for k in expired:
                _pair_fail_until.pop(k, None)
            while len(_pair_fail_until) > 256:
                oldest = min(_pair_fail_until, key=_pair_fail_until.get)
                _pair_fail_until.pop(oldest, None)


def _yahoo_pair(pair: str) -> float | None:
    now = time.time()
    with _cache_lock:
        if _pair_fail_until.get(pair, 0.0) > now:
            return None
        hit = _pair_cache.get(pair)
    if hit and now - hit[1] < _PAIR_TTL:
        return hit[0]
    rate = None
    try:
        with health.span("fx", "yfinance", pair) as sp:
            start = (date.today() - timedelta(days=30)).isoformat()
            # 网络调用硬超时; yfinance 冷启动/内部重试不计入健康 span 之外的等待。
            df = yahoo_data.history(pair, start, timeout=_YAHOO_FX_TIMEOUT)
            s = df["close"].dropna() if "close" in df.columns else None
            if "close" not in df.columns or df.empty or s is None or s.empty:
                sp.ok = False
                sp.error = "无汇率数据"
                _mark_pair_fail(pair, time.time())
                return None
            candidate = float(s.iloc[-1])
            # 与 _cfets_table/_yahoo_pair_history/cache.set_fx_cached 同口径挡
            # <=0: 负汇率 (Yahoo 脏收盘) 会一路传到 build_view 的 mv = mv_local*rate,
            # 市值变负、权重归一与盈亏全错; _pair_rate 的 `if rate:` 只挡得住 0
            if math.isfinite(candidate) and candidate > 0:
                rate = candidate
            else:
                sp.ok = False
                sp.error = f"无效汇率: {candidate!r}"
    except Exception:
        _mark_pair_fail(pair, time.time())
        return None
    completed = time.time()
    if rate is not None:
        with _cache_lock:
            _pair_cache[pair] = (rate, completed)
            _pair_fail_until.pop(pair, None)
            prune_ttl_cache(
                _pair_cache, _PAIR_TTL, now=completed, maxsize=256, ts_index=1
            )
    else:
        _mark_pair_fail(pair, completed)
    return rate


def _pair_rate(a: str, b: str) -> float | None:
    rate = _yahoo_pair(f"{a}{b}=X")
    if rate:
        return rate
    rate = _yahoo_pair(f"{b}{a}=X")
    if rate:
        return 1.0 / rate
    return None


def _cfets_table() -> dict[str, float]:
    global _cfets_cache, _cfets_fail_until
    now = time.time()
    if now < _cfets_fail_until:
        # 刚失败过: 不重复等 8s 超时, 直接让调用方降级到 Yahoo。
        return {"CNY": 1.0}
    if _cfets_cache[1] and now - _cfets_cache[0] < _CFETS_TTL:
        return _cfets_cache[1]
    try:
        ak = _ak()
        with health.span("fx", "cfets", "CNY") as sp:
            df = with_timeout(ak.fx_spot_quote, _CFETS_TIMEOUT)
            if df is None or df.empty:
                sp.ok = False
                sp.error = "无汇率表"
    except Exception:  # noqa: BLE001 - 网络/依赖失败: 短暂冷却后降级 Yahoo
        _cfets_fail_until = now + _CFETS_FAIL_TTL
        return {"CNY": 1.0}
    if df is None or df.empty:
        # 瞬时返回空表同样按失败处理: 不能把 {"CNY": 1.0} 当正常表缓存 15 分钟
        _cfets_fail_until = now + _CFETS_FAIL_TTL
        return {"CNY": 1.0}
    out: dict[str, float] = {"CNY": 1.0}
    try:
        for _, row in df.iterrows():
            parts = str(row["货币对"]).split("/")
            if len(parts) != 2:
                continue
            try:
                mid = (float(row["买报价"]) + float(row["卖报价"])) / 2
            except (TypeError, ValueError):
                continue
            if not math.isfinite(mid) or mid <= 0:
                continue
            base, quote = parts[0].strip().upper(), parts[1].strip().upper()
            if quote == "CNY":
                # "100JPY/CNY" 之类以 100 为报价单位: 折成 1 单位该货币兑 CNY。
                if base == "100JPY":
                    out["JPY"] = mid / 100
                elif base.isalpha() and len(base) == 3:
                    out[base] = mid
            elif base == "CNY" and quote.isalpha() and len(quote) == 3:
                # CNY/KRW、CNY/MYR 等反向报价行: 1 quote = 1/mid CNY,
                # 不解析会让这些币种在 CFETS 表缺失而白白落到 Yahoo/失败兜底。
                out[quote] = 1.0 / mid
    except Exception:  # noqa: BLE001 - 接口列名/结构变化: 冷却后降级 Yahoo
        _cfets_fail_until = now + _CFETS_FAIL_TTL
        return {"CNY": 1.0}
    _cfets_cache = (now, out)
    return out


def _cfets_rate(src: str, dst: str) -> float | None:
    try:
        table = _cfets_table()
    except Exception:
        return None
    if src not in table or dst not in table:
        return None
    if not table[src] or not table[dst]:
        return None
    r = table[src] / table[dst]
    return r if math.isfinite(r) else None


def get_rate(src: str, dst: str, use_ibkr: bool = False) -> float | None:
    # 稳定币计价按 USD 等价: USDT/USDC/FDUSD… 与 USD 同值, 先归一再查表。
    # 不归一的后果: CFETS/Yahoo 法币对都没有 USDT→X 通道, 持仓/自选整行
    # 拿不到汇率被排除出视图; portfolio 的 base_currency 是稳定币时同样中招。
    src, dst = valuation_currency(src), valuation_currency(dst)
    # "-"/"NONE"/空串等数据源占位符不是货币代码: 若放行, 下面会把
    # "-CNY=X" 之类的伪货币对发给 Yahoo, 可能拿回 USD/CNY 汇率 (实测),
    # 把本币资产按美元汇率放大数倍。身份汇率也要先过校验 (("-","-") 不是 1)。
    if not is_currency_code(src) or not is_currency_code(dst):
        return None
    if src == dst:
        return 1.0
    if use_ibkr:
        try:
            from . import ibkr as ibkr_mod

            with health.span("fx", "ibkr", f"{src}/{dst}") as sp:
                rate, reason = ibkr_mod.get_fx_rate_ibkr(src, dst)
                if rate is not None:
                    return rate
                sp.ok = False
                sp.error = reason or "无汇率"
        except Exception:
            pass
    cf = _finite(_cfets_rate(src, dst))
    if cf is not None:
        return cf
    direct = _finite(_pair_rate(src, dst))
    if direct is not None:
        return direct
    if src != "USD" and dst != "USD":
        r1 = _finite(_pair_rate(src, "USD"))
        r2 = _finite(_pair_rate("USD", dst))
        if r1 is not None and r2 is not None:
            return r1 * r2
    return None


def _yahoo_pair_history(pair: str, start_date: str, end_date: str | None = None):
    """Yahoo 货币对日线 → DataFrame(date, close), 失败 None."""
    import pandas as pd

    try:
        with health.span("fx", "yfinance", pair) as sp:
            df = yahoo_data.history(
                pair, start_date, end_date, timeout=_YAHOO_FX_TIMEOUT
            )
            if df is None or df.empty or "close" not in df.columns:
                sp.ok = False
                sp.error = "无汇率历史"
                return None
            out = df[["date", "close"]].copy()
            out["date"] = pd.to_datetime(out["date"], errors="coerce")
            out["close"] = pd.to_numeric(out["close"], errors="coerce")
            out = out.dropna(subset=["date", "close"])
            out = out[out["close"] > 0].sort_values("date").reset_index(drop=True)
            if out.empty:
                sp.ok = False
                sp.error = "无汇率历史"
                return None
            return out
    except Exception:
        return None


def get_fx_history(src: str, dst: str, start_date, end_date=None, refresh: bool = False):
    """历史汇率日线 (1 src → dst): DataFrame(date, close); 失败 None.

    供 K线对比的「比例线」做汇率调整: 跨币种两标的的价格按同一币种相除,
    得到的比值才反映相对估值而非汇率波动。先取 src+dst 直盘, 失败取反向
    再取倒数; 结果按 (src, dst, 起, 止) 进程内缓存 6 小时。
    refresh=True 跳过进程内缓存读取 (用户显式强制刷新)。
    """
    import pandas as pd

    # 与 get_rate 同口径: 稳定币计价按 USD 等价 (比例线汇率调整也要能折算)
    src, dst = valuation_currency(src), valuation_currency(dst)
    # 占位币种 ("-"/"NONE"/空串) 不是货币代码: 否则会拼出 "-CNY=X" 这类
    # 伪货币对, Yahoo 可能返回真实汇率, 静默放大/缩小整条对比线。
    if not is_currency_code(src) or not is_currency_code(dst):
        return None
    # 起止日期统一归一成 YYYY-MM-DD: 调用方传 pd.Timestamp / datetime 时
    # str() 会带上 " 00:00:00", 同一语义的两次调用缓存键不同 (6h 缓存永远
    # 命中不了), 且该字符串会作为 end_date 传给 yfinance (只接受日期字符串)
    start_s = (
        pd.Timestamp(start_date).strftime("%Y-%m-%d")
        if start_date
        else (date.today() - timedelta(days=30)).isoformat()
    )
    end_s = pd.Timestamp(end_date).strftime("%Y-%m-%d") if end_date else ""
    key = (src, dst, start_s, end_s)
    now = time.time()
    hit = _fx_hist_cache.get(key)
    if hit and not refresh and now - hit[0] < _FX_HIST_TTL:
        return hit[1].copy()

    if src == dst:
        df = pd.DataFrame({"date": pd.to_datetime([start_s]), "close": [1.0]})
    else:
        df = _yahoo_pair_history(f"{src}{dst}=X", start_s, end_s or None)
        if df is None:
            inv = _yahoo_pair_history(f"{dst}{src}=X", start_s, end_s or None)
            df = None if inv is None else inv.assign(close=1.0 / inv["close"])
        if df is None:
            return None
    with _cache_lock:
        _fx_hist_cache[key] = (now, df)
        prune_ttl_cache(_fx_hist_cache, _FX_HIST_TTL, now=now, maxsize=128)
    return df.copy()


def fx_series(
    currency: str,
    base: str,
    index,
    start,
    end,
    *,
    refresh: bool = False,
):
    """某币种 → 基础货币的历史折算序列; 失败回退即期汇率.

    返回 pd.Series (index 对齐, 缺失日 ffill/bfill); 无历史且即期也拿不到
    时返回 None, 由调用方决定报错还是跳过。供历史净值回填 / 钱包净值共用。
    """
    import pandas as pd

    currency = (currency or "").upper()
    base = (base or "").upper()
    if currency == base:
        return pd.Series(1.0, index=index, dtype=float)
    df = get_fx_history(currency, base, start, end, refresh=refresh)
    if df is not None and not df.empty and "close" in df.columns:
        s = df[["date", "close"]].copy()
        s["date"] = normalize_dates(s["date"])
        s["close"] = pd.to_numeric(s["close"], errors="coerce")
        s = s.dropna(subset=["date", "close"]).drop_duplicates("date", keep="last")
        if not s.empty:
            return (
                s.set_index("date")["close"]
                .reindex(index)
                .ffill()
                .bfill()
                .astype(float)
            )
    rate = get_rate(currency, base)
    if rate is None or not math.isfinite(float(rate)) or float(rate) <= 0:
        return None
    return pd.Series(float(rate), index=index, dtype=float)


def get_fx_rates(
    base: str, currencies, use_ibkr: bool = False
) -> tuple[dict[str, float], list[str]]:
    """即期汇率 (磁盘读穿): 新鲜期内的直接返回, 缺失/过期才走源链并回写.

    首屏 stale-while-revalidate 的另一半: akshare 首次 import + CFETS 一锤子
    请求 ~10s, 冷进程每屏都付; 落盘后 CLI/页面重复调用秒回。回写只含本次
    新取的汇率, 缓存命中项不重写 (否则 fetched_at 被无限刷新)。
    """
    from . import cache as cache_mod

    base = base.upper()
    curs = list(dict.fromkeys(str(c).upper() for c in currencies))
    # 显式 use_ibkr 时不能复用磁盘缓存里的其它来源汇率: 缓存键只有
    # (base, currency), 不区分来源, 否则 `fx --ibkr` 在 TTL 内会直接拿到
    # 之前 CFETS/Yahoo 的结果, IBKR 根本没执行。UI 侧仍由 _load_fx 自行
    # 读缓存, 不会因此每次渲染都打 IBKR。
    cached, _ages = (
        ({}, {})
        if use_ibkr
        else cache_mod.get_fx_cached(base, curs, ttl=cache_mod.FX_FRESH_TTL)
    )
    rates: dict[str, float] = {}
    missing: list[str] = []
    for ccy in curs:
        if ccy == base:
            rates[ccy] = 1.0
            continue
        if ccy in cached:
            rates[ccy] = cached[ccy]
            continue
        rate = get_rate(ccy, base, use_ibkr=use_ibkr)
        if rate:
            rates[ccy] = rate
        else:
            missing.append(ccy)
    fresh = {c: r for c, r in rates.items() if c != base and c not in cached}
    if fresh:
        cache_mod.set_fx_cached(base, fresh)
    return rates, missing
