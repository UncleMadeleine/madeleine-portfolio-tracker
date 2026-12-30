"""Yahoo Finance 直连取数: 历史 OHLCV 与基本面指标快照.

历史上这两类数据经 OpenBB 的 yfinance provider 封装, 但 OpenBB 本身只是一层
薄适配 (底层仍是 ``yfinance.Ticker.history`` / ``Ticker.get_info``), 却带来
~5s 冷启动与 30+ 个 openbb-* 依赖。这里直接调用 yfinance, 并保持与旧封装
一致的口径:

- 历史K线: 不复权 (``auto_adjust=False``), 与旧 OpenBB 默认 ``splits_only``
  一致; 索引统一成 tz-naive 的 ``date`` 列, 列名小写;
- 基本面: 字段名沿用旧 OpenBB metrics 口径 (``pe_ratio`` / ``book_value`` …
  以及 ``dividend_yield_5y_avg`` 的小数比例), 调用方无需改字段映射。

网络调用仍由调用方通过 ``with_timeout`` 或本模块默认超时兜底, 避免
半开连接/内部重试把 CLI/页面主线程无限挂住。
"""

from __future__ import annotations

import logging
import sys

import pandas as pd

from .deps import yfinance as _yf
from .util import finite_float, normalize_dates, with_timeout


def reset_yfinance_response_cache(*, collect: bool = False) -> bool:
    """清空 yfinance 的 Response lru_cache, 释放其持有的 curl 句柄 (fd).

    yfinance 1.5.x 的 ``YfData.cache_get`` 用 ``lru_cache(64)`` 缓存整个
    ``Response`` 对象; curl_cffi 的响应持有 ``Curl`` 句柄 (eventfd + socket),
    失败响应 (404/限流/退市代码) 同样会被缓存。长驻进程里这些句柄随缓存
    驻留, 累计到 ``RLIMIT_NOFILE`` 后所有文件/网络操作都会 EMFILE —— 保温
    服务曾因此在几天后把持仓/自选静默读成空。

    清空缓存即可释放句柄; ``collect=True`` 再用 gc 回收 Response 的引用环
    (curl 句柄在环里, 仅 cache_clear 不一定立刻析构)。yfinance 未导入时
    是 no-op, 不引入额外冷启动开销。
    """
    if "yfinance" not in sys.modules:
        return False
    try:
        from yfinance.data import YfData
    except Exception:  # noqa: BLE001 - 可选依赖/版本差异不能影响取数
        return False
    cache_clear = getattr(YfData.cache_get, "cache_clear", None)
    if not callable(cache_clear):
        return False
    try:
        cache_clear()
    except Exception:  # noqa: BLE001
        return False
    if collect:
        import gc

        gc.collect()
    return True


class _Fundamentals404Filter(logging.Filter):
    """过滤 yfinance 对 ETF/无基本面标的重复打印的 404 日志。

    yfinance 在 hide_exceptions 模式下会把每个 ``HTTP Error 404: ... No
    fundamentals data found for symbol: X`` 直接当 ERROR 输出; 这些是正常
    结果 (例如 GLD/SGOV 等 ETF 无 fundamentals), 不属于取数故障, 逐轮刷屏
    会淹没真实报错。
    """

    def filter(self, record) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001 - 格式化失败不拦截
            return True
        if "HTTP Error 404" in msg and "No fundamentals data found" in msg:
            return False
        return True


def _install_yfinance_log_filter() -> None:
    logger = logging.getLogger("yfinance")
    if any(getattr(f, "_tracker_fundamentals_404", False) for f in logger.filters):
        return
    flt = _Fundamentals404Filter()
    flt._tracker_fundamentals_404 = True
    logger.addFilter(flt)


#: 历史K线单码请求硬超时 (yfinance 内部可能重试/半开连接)
HISTORY_TIMEOUT = 60.0
#: 基本面 info 单码请求硬超时 (quoteSummary 同样可能 TCP 半开挂死)
INFO_TIMEOUT = 30.0

_OHLC_COLUMNS = ("date", "open", "high", "low", "close", "volume")


def _download(symbol: str, start_date: str, end_date: str | None):
    """单代码日线原始下载 (与旧 OpenBB yfinance provider 同参数口径)."""
    kwargs: dict[str, object] = {
        "tickers": symbol.upper(),
        "start": start_date,
        "interval": "1d",
        "auto_adjust": False,
        "back_adjust": False,
        "actions": False,
        "progress": False,
        "ignore_tz": True,
        "keepna": False,
        "group_by": "ticker",
        "threads": False,
    }
    if end_date:
        # 项目约定 end_date 为闭区间 (见 providers/index._slice_range), 而
        # yfinance 的 end 是开区间 → 加一天, 保证结束日当天那根 K 线不丢。
        kwargs["end"] = (
            pd.Timestamp(end_date) + pd.Timedelta(days=1)
        ).strftime("%Y-%m-%d")
    return _yf().download(**kwargs)


def history(
    symbol: str,
    start_date: str,
    end_date: str | None = None,
    *,
    ensure_volume: bool = False,
    timeout: float = HISTORY_TIMEOUT,
) -> pd.DataFrame:
    """日线历史 → DataFrame(date/open/high/low/close/volume), 升序.

    网络调用放在守护线程里硬超时; 无数据时抛 RuntimeError (调用方按源链降级)。
    """
    try:
        df = with_timeout(_download, timeout, symbol, start_date, end_date)
    finally:
        # 失败/退市代码的响应也会进 yfinance 的 lru_cache, 每次取数后主动
        # 释放, 避免长驻进程累积 curl 句柄 (见 reset_yfinance_response_cache)。
        reset_yfinance_response_cache()
    if df is None or df.empty:
        raise RuntimeError(f"{symbol}: Yahoo 无历史数据")
    if isinstance(df.columns, pd.MultiIndex):
        # 单代码 + group_by="ticker": level 0 只有该代码, 拍平即可
        df = df.droplevel(0, axis=1)
    df = df.rename(columns=str.lower).reset_index()
    date_col = "date" if "date" in df.columns else df.columns[0]
    df = df.rename(columns={date_col: "date"})
    df["date"] = normalize_dates(df["date"])
    df = df.dropna(subset=["date", "close"])
    keep = [c for c in _OHLC_COLUMNS if c in df.columns]
    if ensure_volume and "volume" not in keep:
        df["volume"] = 0.0
        keep.append("volume")
    return df[keep].sort_values("date").reset_index(drop=True)


def info(symbol: str) -> dict:
    """单代码 ``Ticker.get_info()`` 原始快照 (空响应返回 {}).

    与 history 一致放在守护线程里硬超时: get_info 内部可能重试/半开连接,
    裸调用会拖死 fundamentals 的并发池与页面/保温线程。
    """
    _install_yfinance_log_filter()
    try:
        data = with_timeout(
            lambda: _yf().Ticker(symbol).get_info(), INFO_TIMEOUT
        )
        return data or {}
    finally:
        reset_yfinance_response_cache()


def _ttm_dividend_yield_pct(data: dict) -> float | None:
    """Yahoo info → TTM 股息率 (百分数); 无可靠字段返回 None.

    ``dividendYield`` 是前瞻年化口径 (年度分红率 ÷ 现价), 不能冒充 TTM。
    优先用 ``trailingAnnualDividendYield`` (小数比例, 0.0034 = 0.34%),
    缺失时用 ``trailingAnnualDividendRate ÷ 现价`` 计算; 两者都没有则返回
    None, 不回退到前瞻口径。
    """
    trailing = finite_float(data.get("trailingAnnualDividendYield"))
    if trailing is not None:
        # Yahoo 该字段是小数比例, 与 dividendYield 的百分数口径不同
        return trailing * 100.0 if trailing >= 0 else None
    rate = finite_float(data.get("trailingAnnualDividendRate"))
    price = finite_float(data.get("currentPrice"))
    if price is None:
        price = finite_float(data.get("regularMarketPrice"))
    if rate is None or price is None or price <= 0:
        return None
    return rate / price * 100.0 if rate >= 0 else None


def metrics_from_info(symbol: str, data: dict) -> dict | None:
    """yfinance info → 旧 OpenBB metrics 行 (纯函数, 便于离线测试).

    缺 ``52WeekChange`` 的快照按无效处理 —— 旧 OpenBB provider 同样以该字段
    判断数据是否完整, 保留此口径避免基本面覆盖范围发生漂移。
    ``fiveYearAvgDividendYield`` 是百分数 (0.46 = 0.46%), 旧 OpenBB 会 /100
    成小数比例, 这里保持一致 (valuation 的 _fraction_or_percent 依赖该口径)。
    ``dividend_yield`` 保持 Yahoo 前瞻年化百分数; TTM 口径单独放在
    ``dividend_yield_ttm`` (百分数), 两者不混用。
    """
    if not data or data.get("52WeekChange") is None:
        return None
    five_year = finite_float(data.get("fiveYearAvgDividendYield"))
    return {
        "symbol": symbol,
        "currency": data.get("currency"),
        "market_cap": finite_float(data.get("marketCap")),
        "pe_ratio": finite_float(data.get("trailingPE")),
        "forward_pe": finite_float(data.get("forwardPE")),
        "price_to_book": finite_float(data.get("priceToBook")),
        "dividend_yield": finite_float(data.get("dividendYield")),
        # TTM 口径: 优先 trailingAnnualDividendYield, 不用前瞻 dividendYield
        "dividend_yield_ttm": _ttm_dividend_yield_pct(data),
        "dividend_yield_5y_avg": None if five_year is None else five_year / 100.0,
        "payout_ratio": finite_float(data.get("payoutRatio")),
        "eps_ttm": finite_float(data.get("trailingEps")),
        "book_value": finite_float(data.get("bookValue")),
    }


def metrics_row(symbol: str) -> dict:
    """单代码 yfinance 指标行; 无有效数据时抛 RuntimeError."""
    row = metrics_from_info(symbol, info(symbol))
    if row is None:
        raise RuntimeError(f"{symbol}: 数据源未返回估值指标")
    return row
