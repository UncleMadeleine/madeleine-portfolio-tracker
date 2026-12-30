"""行情门面 (facade): 全部取数路由到 tracker.providers 数据层.

本模块只保留稳定的历史 API (get_quote / get_quotes / get_history / get_ohlc 与
Quote 数据结构), 供 CLI/页面/测试使用; 路由、降级与市场域隔离逻辑见 providers 包:
  - GlobalStocksProvider: 美股/港股/全球 (IBKR 优先 → yfinance → 港股 akshare 兜底)
  - CNStocksProvider: A股/B股 (.SS/.SZ/.BJ) 固定 akshare 优先 → yfinance
  - CryptoProvider: 加密货币 (BASE-QUOTE) 走 Binance → yfinance
"""

from __future__ import annotations


import pandas as pd

from .providers.base import Quote  # noqa: F401 - 再导出, 既有导入路径保持不变
from .providers.crypto import CryptoProvider  # noqa: F401
from .providers.cn_stocks import CNStocksProvider  # noqa: F401
from .providers.global_stocks import GlobalStocksProvider  # noqa: F401 - 再导出
from .providers.orchestration import get_history, get_quotes
from .symbols import (
    index_allows_nonpositive,
    is_currency_code,
    parse,
    valuation_currency,
)
from . import cache as cache_mod

__all__ = [
    "Quote",
    "get_quote",
    "get_quotes",
    "get_history",
    "get_ohlc",
    "ohlc_cache_key",
    "index_ohlc_cache_key",
    "get_index_history",
    "effective_currency",
]


def get_quote(
    symbol: str,
    prefer_akshare: bool = False,
    crypto_source: str = "auto",
    refresh: bool = False,
) -> Quote:
    """单代码实时行情 (prefer_akshare 仅影响港股源顺序; crypto 域读 crypto_source).

    与批量路径共用进程内负缓存: TTL 内全部源失败过的代码不再发起网络
    (单代码 yfinance 一次失败 8s+, CLI 循环多码查询会串行卡死)。
    refresh=True: 清掉该代码的负缓存后立即重试 (显式强制刷新)。
    """
    from .providers import orchestration as orch
    from .providers.base import resolve

    p = parse(symbol)
    if refresh or prefer_akshare or crypto_source != "auto":
        # 显式指定源时清掉负缓存: 否则默认链上一次失败会挡住新指定的源。
        orch.neg_clear(p.yahoo)
    elif orch.neg_cached(p.yahoo):
        raise RuntimeError(
            f"{p.yahoo}: 近期全部数据源失败 (负缓存), 稍后自动重试"
        )
    try:
        if p.type in ("global", "cn"):
            from . import source_order as source_order_mod
            from . import storage

            if source_order_mod.configured(p.type, "quote") is not None:
                settings = storage.load_settings(storage.SETTINGS_PATH)
                quotes, errs, _notes = get_quotes(
                    [p.yahoo],
                    prefer_akshare=prefer_akshare,
                    use_ibkr=bool(settings.get("use_ibkr")),
                    use_longport=bool(settings.get("use_longport")),
                    crypto_source=crypto_source,
                    refresh=refresh,
                    # 单代码入口有显式源顺序时同样不能被其它源的缓存短路
                    source_strict=True,
                )
                quote = quotes.get(p.yahoo)
                if quote is None:
                    raise RuntimeError(
                        errs.get(p.yahoo) or f"{p.yahoo}: 行情缺失"
                    )
                return quote
        prefer = crypto_source if p.type == "crypto" else prefer_akshare
        return resolve(p.type).fetch_quote(p, prefer_first=prefer)
    except Exception:
        orch.neg_mark(p.yahoo)
        raise


def effective_currency(symbol: str) -> str:
    """代码的展示/折算币种: 优先取本地行情缓存自报币种, 否则用代码规范推导.

    parse(symbol).currency 对多柜台/多币种交易所只是市场默认值: 例如港股
    美元柜台 (09070.HK → 9070.HK) parse 只能给 HKD, .L 的美元计价 ETF 给
    GBP, .IL 的 USD GDR 给 GBP。行情缓存新鲜/陈旧期内已有数据源自报币种时
    以它为准 (K线标签、比值汇率调整与行情表币种保持一致); 无缓存时回退静态
    推导, 不额外发网络请求。
    """
    p = parse(symbol)
    try:
        q = cache_mod.get_cached([p.yahoo], ttl=cache_mod.STALE_TTL).get(p.yahoo)
        ccy = getattr(q, "currency", None) if q is not None else None
        if ccy and is_currency_code(ccy):
            return valuation_currency(ccy)
    except Exception:  # noqa: BLE001 - 缓存不可用不影响静态兜底
        pass
    return valuation_currency(p.currency)


def ohlc_cache_key(
    symbol: str,
    prefer_akshare: bool = False,
    use_ibkr: bool = False,
    use_longport: bool = False,
    crypto_source: str = "auto",
) -> str:
    """股票/加密 K线磁盘缓存键 (与 get_ohlc 共用, 供 GC 判断当前源签名)."""
    p = parse(symbol)
    src_sig = ""
    if prefer_akshare or use_ibkr or use_longport or crypto_source != "auto":
        src_sig = (
            f"|a{int(prefer_akshare)}i{int(use_ibkr)}"
            f"l{int(use_longport)}c{crypto_source}"
        )
    from . import eodhd as eodhd_mod
    from . import source_order as source_order_mod

    src_sig += eodhd_mod.cache_signature()
    order_sig = source_order_mod.signature()
    if order_sig:
        src_sig += f"|o{order_sig}"
    return f"{p.yahoo}{src_sig}"


def index_ohlc_cache_key(symbol: str) -> str:
    """指数 K线磁盘缓存键 (index: 前缀 + 当前 source_order 签名)."""
    from . import source_order as source_order_mod

    p = parse(symbol)
    key = f"index:{p.yahoo}"
    order_sig = source_order_mod.signature()
    if order_sig:
        key += f"|o{order_sig}"
    return key


def get_ohlc(
    symbol: str,
    months: int = 12,
    prefer_akshare: bool = False,
    refresh: bool = False,
    use_ibkr: bool = False,
    use_longport: bool = False,
    start_date: str | None = None,
    end_date: str | None = None,
    crypto_source: str = "auto",
    cache_ttl: int | None = None,
) -> pd.DataFrame:
    """K线日线数据 (date/open/high/low/close/volume, 升序), 带磁盘缓存与清洗.

    ``cache_ttl`` 可覆盖默认 30 分钟 OHLC 新鲜期: 保温线程用它把日线缓存
    延长到 6h, 避免 5 分钟一轮的行情保温顺带重复拉历史。
    惰性导入 charting (plotly 较重), 避免拖慢其它子命令.
    """
    from .charting import clean_ohlc

    # 只要指定了任一端日期就是「区间查询」: 结果可能被截断, 不能当作完整
    # months 窗口读写 (key 只有 symbol+months), 否则会把截断数据污染进缓存
    is_range = start_date is not None or end_date is not None
    cache_key = ohlc_cache_key(
        symbol,
        prefer_akshare=prefer_akshare,
        use_ibkr=use_ibkr,
        use_longport=use_longport,
        crypto_source=crypto_source,
    )
    if not refresh and not is_range:
        cached = cache_mod.get_ohlc_cached(cache_key, months, ttl=cache_ttl)
        if cached is not None:
            return cached
    raw = get_history(
        symbol,
        months=months,
        start_date=start_date,
        end_date=end_date,
        prefer_akshare=prefer_akshare,
        use_ibkr=use_ibkr,
        use_longport=use_longport,
        crypto_source=crypto_source,
    )
    # 长桥翻页中途失败的截断序列带 partial 标记: 只用于本次展示, 不写成
    # 完整 months 窗口的缓存, 否则下次会命中缺去年数据的「完整」K线。
    partial = bool(getattr(raw, "attrs", {}).get("partial"))
    df = clean_ohlc(raw)
    if not df.empty and not is_range and not partial:
        cache_mod.set_ohlc_cached(cache_key, months, df)
    return df


# 指数 K 线磁盘缓存统一存一份「最大已拉取窗口」(固定 slot, 不再按月份拆多行):
# 12/24/60 个月等请求都读同一行、本地按日期切片; 首次至少预取 60 个月 (UI 最大
# 范围), 后续只有请求超过已缓存窗口时才扩窗重取。
_INDEX_CACHE_SLOT = 0
_INDEX_CANONICAL_MONTHS = 60
_INDEX_HORIZON_PREFIX = "index_horizon:"


def _slice_index_months(df: pd.DataFrame, months: int) -> pd.DataFrame:
    """按「近 N 个月」(N*31 天, 与 get_history 口径一致) 本地切片."""
    from datetime import date, timedelta

    from .util import normalize_dates

    cutoff = pd.Timestamp(date.today() - timedelta(days=int(months) * 31))
    dates = normalize_dates(df["date"])
    out = df.loc[dates >= cutoff]
    return out.sort_values("date").reset_index(drop=True)


def get_index_history(
    symbol: str,
    months: int = 12,
    refresh: bool = False,
    start_date: str | None = None,
    end_date: str | None = None,
) -> pd.DataFrame:
    """指数历史K线 (IX.<KEY>): 独立于股票 get_ohlc, 缓存键加 index: 前缀隔离.

    返回数据的**原生粒度**由数据源决定 (水泥网 CEMPI 端点为周K, 其余日K),
    调用方用 charting.infer_native_period / resolve_period 兜底判定,
    不得假设恒为日K。指数域不参与 IBKR 批量行情, 故无 use_ibkr /
    prefer_akshare 参数; 默认中国指数 akshare 优先, 其余 yfinance 主源,
    也可在设置页拖动排序 (source_order.index.history)。

    磁盘缓存一份历史供所有 months 共用 (6h TTL): 非区间查询首次至少拉 60
    个月, 12/24/60 个月请求都本地切片命中同一份缓存; 只有请求超过已缓存
    窗口 (如 120 个月) 才扩窗重取并覆盖。这样避免同一指数按月份范围拆成
    多份磁盘缓存/重复打源限流; 显式 start_date/end_date 区间查询仍绕过
    缓存, 防止截断数据污染完整窗口。
    """
    from .charting import clean_ohlc

    p = parse(symbol)
    if p.type != "index":
        raise ValueError(f"{p.yahoo}: 不是指数代码 (指数代码规范 IX.<KEY>, 如 IX.DXY)")

    key = index_ohlc_cache_key(symbol)
    is_range = start_date is not None or end_date is not None
    want = max(1, int(months))
    target = max(want, _INDEX_CANONICAL_MONTHS)
    meta_key = f"{_INDEX_HORIZON_PREFIX}{key}"
    horizon = 0
    if not refresh and not is_range:
        cached = cache_mod.get_ohlc_cached(
            key, _INDEX_CACHE_SLOT, ttl=cache_mod.INDEX_OHLC_TTL
        )
        if cached is not None:
            raw_horizon = cache_mod.get_json_cached(
                meta_key, ttl=cache_mod.INDEX_OHLC_TTL
            )
            try:
                horizon = int(raw_horizon)
            except (TypeError, ValueError):
                horizon = 0
            if horizon >= want and not cached.empty:
                return _slice_index_months(cached, want)
        if horizon >= target:
            target = horizon
    fetch_months = want if is_range else target
    df = clean_ohlc(
        get_history(
            symbol,
            months=fetch_months,
            start_date=start_date,
            end_date=end_date,
        ),
        # FRED 利率/利差 (10Y-2Y 倒挂、信用利差) 与现成 ERP 可为 0 或负;
        # 股票/指数点位仍走默认的非正价格清洗。
        allow_nonpositive=index_allows_nonpositive(p.yahoo[3:]),
    )
    if is_range or df.empty:
        return df
    cache_mod.set_ohlc_cached(key, _INDEX_CACHE_SLOT, df)
    cache_mod.set_json_cached(meta_key, target)
    return _slice_index_months(df, want)
