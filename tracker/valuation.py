"""估值指标: PE / PB / 股息率的最新快照与历史曲线.

定位与 `tracker.fundamentals` 区分:
  - fundamentals 只负责 PB/市值提醒所需的每股净资产与总市值, 结果落
    fundamentals 表 (6h), 供自选/阈值规则复用;
  - 本模块服务「基本面分析」页的估值子视图: 一次取回 PE(TTM)/Forward PE/
    PB/股息率(前瞻)/TTM 股息率/5 年平均股息率/每股收益/每股净资产/总市值,
    并可按代码取 PE/PB 的历史序列。这里不做提醒规则, 也不改组合快照。

数据源:
  - 最新快照: yfinance `Ticker.get_info`; yfinance 不可用时, 若配置了
    EODHD (BYOK), 回退到一次 `eodhd.fundamentals` (只补快照字段, 不额外发请求)。
    yfinance 的 `dividendYield` 是前瞻年化百分数 (3.68 = 3.68%), 而
    `fiveYearAvgDividendYield` 在 tracker.yahoo_data 里已统一 /100 成小数比例,
    两个口径不同, 读取时分别处理。TTM 股息率单独取
    `trailingAnnualDividendYield` (缺失时用 `trailingAnnualDividendRate ÷ 现价`),
    由 tracker.yahoo_data 归一成百分数, 不拿前瞻 `dividendYield` 冒充。
    TTM 缺失时的源链直接复用 settings.source_order.<domain>.quote, 过滤出
    yfinance / 长桥 DividendRatioTtm / IBKR generic tick 456 / EODHD;
    补值结果按源顺序签名单独缓存 6h, 不刷新快照本体时间。
  - 历史 PE/PB: akshare 百度股市通 (A股/港股/美股)。百度接口按
    「近一年/近三年/…」返回日频估值, 这里再按用户选择的月数截断;
    结果写入通用 series_cache (6h), 切换页面/进程不重复拉取。
  - 快照落 json_cache (6h): 进程重启/CLI 与页面切换不再重复回源;
    refresh=True 跳过内存与磁盘缓存。

负值口径: PE/PB 为负 (亏损/负净资产) 时视为「无意义」返回 None, 历史曲线
同样只保留 >0 的点 —— 否则曲线会跨 0 轴, 分位/均值也会被负值污染。
"""

from __future__ import annotations

import hashlib
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, fields, replace

import pandas as pd

from . import cache as cache_mod
from . import yahoo_data
from .symbols import Market, ParsedSymbol, normalize, parse
from .util import finite_float as _finite
from .util import first_column as _column
from .util import non_negative_float as _non_negative
from .util import positive_float as _positive
from .util import prune_ttl_cache
from .util import with_timeout

#: 最新快照缓存 (秒); 估值倍数是低频报表数据, 6h 足够
_SNAPSHOT_TTL = 21600
#: json_cache 里的快照前缀 (与 filings: 等其它业务隔离, 便于按前缀清理)
_SNAPSHOT_KEY = "valuation_snapshot:"
#: 历史估值曲线缓存 (秒)
_HISTORY_TTL = 21600
#: akshare 百度接口没有内置 timeout, 用守护线程硬超时避免页面卡死
_HISTORY_TIMEOUT = 15.0

#: 支持历史曲线的市场 (百度股市通覆盖)
_HISTORY_MARKETS = (Market.CN, Market.BJ, Market.HK, Market.US)

#: TTM 股息率兜底结果缓存 (快照本身没有该指标时, LongPort/EODHD 的补充值)。
#: 与估值快照分开缓存, 避免回填 TTM 时刷新 PE/PB 的 fetched_at。
_TTM_FALLBACK_KEY = "ttm_yield_fallback:"
_TTM_FALLBACK_TTL = 21600
_MISSING = object()

METRIC_PE = "pe"
METRIC_PB = "pb"
METRIC_LABELS = {
    METRIC_PE: "市盈率 (TTM)",
    METRIC_PB: "市净率",
}
METRIC_INDICATORS = {
    METRIC_PE: "市盈率(TTM)",
    METRIC_PB: "市净率",
}

_snapshot_lock = threading.Lock()
_snapshot_cache: dict[str, tuple[float, "ValuationSnapshot"]] = {}


@dataclass(frozen=True)
class ValuationSnapshot:
    """单只股票的最新估值快照 (比例类字段均为百分数)."""

    symbol: str
    market_label: str
    currency: str
    pe_ttm: float | None = None
    #: 东财实时「市盈率(动)」(Quote.pe_dynamic); 与 PE(TTM) 口径不同, 单独展示
    pe_dynamic: float | None = None
    forward_pe: float | None = None
    pb: float | None = None
    #: Yahoo dividendYield: 前瞻年化口径 (百分数)
    dividend_yield_pct: float | None = None
    #: TTM 口径: 最近 12 个月已派息 ÷ 股价 (百分数)
    dividend_yield_ttm_pct: float | None = None
    dividend_yield_5y_avg_pct: float | None = None
    payout_ratio_pct: float | None = None
    eps_ttm: float | None = None
    book_value: float | None = None
    market_cap: float | None = None
    source: str = "yfinance"
    fetched_at: float = 0.0


def normalize_stock_input(raw: str) -> str:
    """宽松股票代码输入 → Yahoo 规范代码 (估值页 / CLI 共用).

    支持 601398 (补 .SS) / 1398 (补 .HK) 这类纯数字简写; 带后缀或美股
    ticker 走统一 normalize。空输入/畸形代码/非股票市场抛 ValueError。
    """
    from . import ah_premium

    s = str(raw or "").strip()
    if not s:
        raise ValueError("股票代码不能为空")
    if "." not in s and s.isdigit():
        symbol = (
            ah_premium.normalize_a_symbol(s)
            if len(s) == 6
            else ah_premium.normalize_h_symbol(s)
        )
    else:
        symbol = normalize(s)
    p = parse(symbol)
    if p.market in (Market.CRYPTO, Market.INDEX):
        raise ValueError(f"{p.yahoo}: 估值指标仅支持股票, 不支持 {p.market_label}")
    return p.yahoo


def _percent(value: object) -> float | None:
    """确定是比例的值 → 百分数 (payout_ratio 始终为比例, 可 >100%)."""
    f = _non_negative(value)
    return f * 100.0 if f is not None else None


def _fraction_or_percent(value: object) -> float | None:
    """兼容「小数比例」与「百分数」两种数据源口径.

    `dividend_yield_5y_avg` 由 tracker.yahoo_data 统一 /100 成小数比例
    (0.0529 = 5.29%), 但不同源/历史缓存可能直接给 5.29。绝对值 ≤1 视为
    比例 (股息率 100% 以上极罕见), 否则按百分数使用。
    """
    f = _non_negative(value)
    if f is None:
        return None
    return f * 100.0 if f <= 1.0 else f


def _snapshot_from_metrics(
    symbol: str, data: dict, *, fetched_at: float | None = None
) -> ValuationSnapshot:
    """yfinance metrics 行 → ValuationSnapshot (纯函数, 便于离线测试)."""
    p = parse(symbol)
    # 市值/股本单位跟随报价币种 (A/H 两地代码各自以当地价格计市值)。
    return ValuationSnapshot(
        symbol=p.yahoo,
        market_label=p.market_label,
        currency=p.currency,
        pe_ttm=_positive(data.get("pe_ratio")),
        forward_pe=_positive(data.get("forward_pe")),
        pb=_positive(data.get("price_to_book")),
        # yfinance 的 dividendYield 已经是百分数, 不再 ×100
        dividend_yield_pct=_non_negative(data.get("dividend_yield")),
        # tracker.yahoo_data 已把 trailingAnnualDividendYield 归一成百分数
        dividend_yield_ttm_pct=_non_negative(data.get("dividend_yield_ttm")),
        dividend_yield_5y_avg_pct=_fraction_or_percent(
            data.get("dividend_yield_5y_avg")
        ),
        # yfinance 的 payoutRatio 为比例 (0.2955 = 29.55%); 该指标可以
        # 合法地超过 100% (如 PFE 2.457), 不能套用「≤1 才 ×100」的启发式,
        # 否则 245.7% 会被显示成 2.46%。
        payout_ratio_pct=_percent(data.get("payout_ratio")),
        eps_ttm=_positive(data.get("eps_ttm")),
        book_value=_positive(data.get("book_value")),
        market_cap=_positive(data.get("market_cap")),
        source="yfinance",
        fetched_at=time.time() if fetched_at is None else fetched_at,
    )


def _snapshot_payload(snap: ValuationSnapshot) -> dict:
    """ValuationSnapshot → 可 JSON 序列化的 dict (字段名与 dataclass 一致)."""
    return {f.name: getattr(snap, f.name) for f in fields(ValuationSnapshot)}


def _snapshot_from_payload(payload: object) -> ValuationSnapshot | None:
    """json_cache 载荷 → ValuationSnapshot; 缺字段/类型损坏返回 None."""
    if not isinstance(payload, dict):
        return None
    names = {f.name for f in fields(ValuationSnapshot)}
    kwargs = {k: v for k, v in payload.items() if k in names}
    try:
        return ValuationSnapshot(**kwargs)
    except (TypeError, ValueError):
        return None


def _snapshot_from_disk(symbol: str) -> ValuationSnapshot | None:
    """读 6h 磁盘快照; 损坏/过期/旧 schema 按未命中处理.

    旧版本快照没有 ``dividend_yield_ttm_pct`` 字段: 直接命中会让 TTM 股息率
    在 6h 内一直显示空, 因此把缺少该字段的旧载荷当作未命中, 回源一次。
    """
    payload = cache_mod.get_json_cached(
        f"{_SNAPSHOT_KEY}{symbol}", ttl=_SNAPSHOT_TTL
    )
    if isinstance(payload, dict) and "dividend_yield_ttm_pct" not in payload:
        return None
    return _snapshot_from_payload(payload)


def _fetch_metrics_row(symbol: str) -> dict:
    """yfinance info → metrics dict; 无结果时抛 RuntimeError."""
    return yahoo_data.metrics_row(symbol)


def _fetch_eodhd_snapshot(
    p: ParsedSymbol, *, fetched_at: float
) -> ValuationSnapshot:
    """EODHD 基本面 → 估值快照 (yfinance 失败时的可选兜底).

    EODHD 的比例字段是小数 (0.0034 = 0.34%), 统一用 _fraction_or_percent /
    _percent 归一; 只有配置了 token 且 yfinance 确实失败时才会走到这里,
    不会为正常快照额外消耗 EODHD 额度。
    """
    from . import eodhd as eodhd_mod

    data = eodhd_mod.fundamentals(p.yahoo)
    return ValuationSnapshot(
        symbol=p.yahoo,
        market_label=p.market_label,
        currency=str(data.get("currency") or p.currency),
        pe_ttm=_positive(data.get("pe_ratio")),
        forward_pe=_positive(data.get("forward_pe")),
        pb=_positive(data.get("price_to_book")),
        dividend_yield_pct=_fraction_or_percent(data.get("dividend_yield")),
        dividend_yield_ttm_pct=_fraction_or_percent(
            data.get("dividend_yield_ttm")
        ),
        dividend_yield_5y_avg_pct=None,
        payout_ratio_pct=_percent(data.get("payout_ratio")),
        eps_ttm=_positive(data.get("eps_ttm")),
        book_value=_positive(data.get("book_value")),
        market_cap=_positive(data.get("market_cap")),
        source="eodhd",
        fetched_at=fetched_at,
    )


def _with_dynamic_pe(snap: ValuationSnapshot) -> ValuationSnapshot:
    """用行情缓存里的东财实时 PE(动) 补充快照 (无则原样返回).

    只读 5 分钟行情缓存, 不发网络请求; 组合页/自选页先打开时, 估值页可以
    顺带看到更实时的动态 PE。PE(TTM) 保持原口径, 两者不互相覆盖。
    """
    try:
        q = cache_mod.get_cached([snap.symbol]).get(snap.symbol)
    except Exception:  # noqa: BLE001 - 缓存读失败不影响估值快照
        return snap
    pe = getattr(q, "pe_dynamic", None) if q is not None else None
    if pe is None or pe == snap.pe_dynamic:
        return snap
    return replace(snap, pe_dynamic=pe)


def _fetch_akshare_snapshot(
    p: ParsedSymbol, *, fetched_at: float
) -> ValuationSnapshot:
    """A/H 股 yfinance 失败时的免费实时兜底: 东财现价 + PB/市值/PE(动).

    东财 push2 不提供 TTM 口径, 因此 pe_ttm 留空, 只写 pe_dynamic;
    页面会把它单独显示为「PE (动)」, 不冒充 PE(TTM)。
    """
    from . import prices

    quotes, errors, _notes = prices.get_quotes([p.yahoo], prefer_akshare=True)
    q = quotes.get(p.yahoo)
    if q is None:
        raise RuntimeError(errors.get(p.yahoo) or f"{p.yahoo}: akshare 行情不可用")
    pb = (
        q.price / q.book_value
        if q.book_value is not None and q.book_value > 0 and q.price > 0
        else None
    )
    return ValuationSnapshot(
        symbol=p.yahoo,
        market_label=p.market_label,
        currency=q.currency,
        pb=pb,
        market_cap=q.market_cap,
        pe_dynamic=getattr(q, "pe_dynamic", None),
        # 东财不可达时会回落新浪: 快照来源跟随实际命中的行情源, 页面才能
        # 显示 "akshare / 东财" 还是 "akshare / 新浪"。
        source=q.source or "akshare_em",
        fetched_at=fetched_at,
    )


def fetch_snapshot(symbol: str, *, refresh: bool = False) -> ValuationSnapshot:
    """取单只股票的最新估值快照 (内存 + 磁盘 6h; refresh=True 穿透)."""
    p = parse(normalize(symbol))
    if p.market in (Market.CRYPTO, Market.INDEX):
        raise ValueError(f"{p.yahoo}: 估值指标仅支持股票, 不支持 {p.market_label}")

    now = time.time()
    if not refresh:
        with _snapshot_lock:
            hit = _snapshot_cache.get(p.yahoo)
        if hit is not None and now - hit[0] < _SNAPSHOT_TTL:
            return hit[1]

        # 进程重启 / CLI 与页面切换: 先吃 6h 磁盘快照, 避免重复回源。
        disk = _snapshot_from_disk(p.yahoo)
        if disk is not None:
            # 磁盘快照可能是在行情缓存为空时写入的; 若现在有实时 PE(动),
            # 顺带补上 (只改内存返回值, 不回写磁盘, 保持 6h 快照不变)。
            disk = _with_dynamic_pe(disk)
            # 内存新鲜度沿用原始抓取时间, 不能重置成 now: 否则会变相延长磁盘
            # 快照的 6h TTL, 磁盘过期后内存仍继续命中。损坏的时间戳按 now 处理,
            # 避免后续 `now - fetched_at` 直接抛 TypeError。
            ts = _finite(disk.fetched_at) or now
            with _snapshot_lock:
                _snapshot_cache[p.yahoo] = (ts, disk)
                prune_ttl_cache(
                    _snapshot_cache, _SNAPSHOT_TTL, now=now, maxsize=2048
                )
            return disk

    try:
        data = _fetch_metrics_row(p.yahoo)
    except Exception as primary_error:
        # yfinance 失败时的兜底顺序:
        #   A股/北交所/港股 → 东财实时 (免费, 有现价/PB/市值/PE动)
        #   其它市场        → EODHD (BYOK, 有 PE/PB/股息等)
        # 两个兜底都失败时抛回 yfinance 的原始异常, 保持页面/CLI 错误稳定。
        snap = None
        if p.market in (Market.CN, Market.BJ, Market.HK):
            try:
                snap = _fetch_akshare_snapshot(p, fetched_at=now)
            except Exception:  # noqa: BLE001 - 继续尝试 EODHD
                snap = None
        if snap is None:
            from . import eodhd as eodhd_mod

            if not eodhd_mod.available():
                raise
            try:
                snap = _fetch_eodhd_snapshot(p, fetched_at=now)
            except Exception as eodhd_error:
                raise primary_error from eodhd_error
    else:
        snap = _snapshot_from_metrics(p.yahoo, data, fetched_at=now)

    snap = _with_dynamic_pe(snap)
    with _snapshot_lock:
        _snapshot_cache[p.yahoo] = (now, snap)
        prune_ttl_cache(_snapshot_cache, _SNAPSHOT_TTL, now=now, maxsize=2048)
    cache_mod.set_json_cached(f"{_SNAPSHOT_KEY}{p.yahoo}", _snapshot_payload(snap))
    return snap


def _source_order_signature() -> str:
    """TTM 兜底缓存指纹: 源顺序 + 各源可用性/角色开关.

    只改 ``use_ibkr`` / ``use_longport``、补 EODHD token 或调整其角色时,
    quote 链本身可能不变, 但本次实际会执行的源变了。旧负缓存若继续命中,
    新源会在 6h 内一直不生效; 把可用性一起纳入签名即可立即失效。
    """
    parts: list[str] = ["order="]
    try:
        from . import source_order

        parts.append(source_order.signature())
    except Exception:  # noqa: BLE001 - 设置读取失败按无签名处理
        pass
    try:
        from . import storage

        settings = storage.load_settings(storage.SETTINGS_PATH)
        parts.append(f"ibkr={int(bool(settings.get('use_ibkr')))}")
        parts.append(f"lp={int(bool(settings.get('use_longport')))}")
    except Exception:  # noqa: BLE001 - 设置文件不可用时忽略开关
        pass
    try:
        from . import eodhd as eodhd_mod

        cfg = eodhd_mod.load_config()
        parts.append(f"eod={int(eodhd_mod.available(cfg))}")
        parts.append(f"eq={cfg.get('quotes')}")
        parts.append(f"ef={cfg.get('fundamentals')}")
    except Exception:  # noqa: BLE001 - EODHD 未安装/配置损坏时忽略角色
        pass
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:12]


def _ttm_source_config() -> dict[str, bool]:
    """本次 TTM 取数可实际参与的源 (开关、凭据、已有连接).

    ``use_ibkr`` / ``use_longport`` 关闭时源链里仍会列出该源, 但 fetcher 会
    直接返回空。判断否定缓存时要区分「源没参与」与「源参与但这次没拿到」。
    """
    flags = {"longport": False, "ibkr": False, "eodhd": False}
    try:
        from . import storage

        settings = storage.load_settings(storage.SETTINGS_PATH)
        flags["longport"] = bool(settings.get("use_longport"))
        flags["ibkr"] = bool(settings.get("use_ibkr"))
    except Exception:  # noqa: BLE001 - 设置不可用时按开关关闭处理
        pass
    try:
        from . import longport

        flags["longport"] = flags["longport"] or longport.has_context()
    except Exception:  # noqa: BLE001 - 长桥未安装按不可用处理
        pass
    try:
        from . import ibkr

        flags["ibkr"] = flags["ibkr"] or ibkr.has_connection()
    except Exception:  # noqa: BLE001 - IBKR 未安装按不可用处理
        pass
    try:
        from . import eodhd as eodhd_mod

        cfg = eodhd_mod.load_config()
        flags["eodhd"] = bool(
            eodhd_mod.available(cfg)
            and eodhd_mod.fundamentals_mode(cfg) != "off"
        )
    except Exception:  # noqa: BLE001 - EODHD 未配置按不可用处理
        pass
    return flags


def _ttm_source_applicable(
    source: str, symbol: str, flags: dict[str, bool]
) -> bool:
    """该源理论上能覆盖此代码 (不等于本次一定拿到数据).

    用于区分「源确实不覆盖该市场」(可以写否定缓存) 与「源覆盖但当前不可用」
    (登录/Gateway/限流等临时状态, 不能把否定结果缓存 6h)。
    """
    if source == "yfinance":
        return True
    try:
        p = parse(symbol)
    except ValueError:
        return False
    if p.type not in ("global", "cn"):
        return False
    if source == "longport":
        if not flags.get("longport"):
            return False
        from . import longport

        # 与行情/历史域过滤完全一致: B 股/SG/沪深可转债等长桥不覆盖的品种
        # 不能算「参与了但没拿到」, 否则每次都会卡在待重试状态不写否定缓存。
        return bool(longport.can_access(p))
    if source == "ibkr":
        if not flags.get("ibkr"):
            return False
        return p.market not in (
            Market.CN,
            Market.BJ,
            Market.CRYPTO,
            Market.INDEX,
        )
    if source == "eodhd":
        if not flags.get("eodhd"):
            return False
        from . import eodhd as eodhd_mod

        return bool(eodhd_mod.yahoo_to_eodhd(p.yahoo))
    return False


def _read_ttm_fallback(symbol: str, sig: str | None = None):
    """读 TTM 兜底缓存; 未命中/载荷损坏/源状态已变返回 _MISSING.

    区分「缓存了 None」(确认无数据) 与未命中; 旧版载荷没有 sig 字段,
    按未命中处理, 让新配置的源顺序立即生效。
    """
    payload = cache_mod.get_json_cached(
        f"{_TTM_FALLBACK_KEY}{symbol}", ttl=_TTM_FALLBACK_TTL
    )
    if not isinstance(payload, dict) or not payload.get("checked"):
        return _MISSING
    expected = _source_order_signature() if sig is None else sig
    if payload.get("sig") != expected:
        return _MISSING
    value = payload.get("value")
    if value is None:
        return None
    parsed = _non_negative(value)
    return parsed if parsed is not None else _MISSING


def _write_ttm_fallback(
    symbol: str, value: float | None, source: str, sig: str | None = None
) -> None:
    """写 TTM 兜底缓存 (含确认无数据的 None)."""
    cache_mod.set_json_cached(
        f"{_TTM_FALLBACK_KEY}{symbol}",
        {
            "value": value,
            "checked": True,
            "source": source,
            "sig": _source_order_signature() if sig is None else sig,
        },
    )


def _cached_valuation_snapshot(symbol: str) -> ValuationSnapshot | None:
    """只读内存/磁盘估值快照, 不触发任何网络请求."""
    now = time.time()
    with _snapshot_lock:
        hit = _snapshot_cache.get(symbol)
    if hit is not None and now - hit[0] < _SNAPSHOT_TTL:
        return hit[1]
    return _snapshot_from_disk(symbol)


def _ttm_from_yfinance(
    symbols: list[str], *, refresh: bool = False
) -> dict[str, float | None]:
    """Yahoo trailingAnnualDividendYield (百分数); 失败代码不出现在结果中.

    ``refresh=False`` 时优先复用估值快照 6h 缓存: 来源是 yfinance 就直接
    取 TTM; 来源是东财/EODHD 说明 Yahoo 已经试过且失败, 不再重复请求。
    """
    from . import yahoo_data

    out: dict[str, float | None] = {}
    pending: list[str] = list(symbols)
    if not refresh:
        pending = []
        for sym in symbols:
            snap = _cached_valuation_snapshot(sym)
            if snap is None:
                pending.append(sym)
            elif snap.source == "yfinance":
                out[sym] = snap.dividend_yield_ttm_pct
            else:
                # 快照来自兜底源 (东财/EODHD) => Yahoo 已试过且失败, 负结果
                out[sym] = None

    def _one(sym: str):
        try:
            row = yahoo_data.metrics_row(sym)
        except Exception:  # noqa: BLE001 - 单代码失败只跳过该代码
            return sym, _MISSING
        return sym, _non_negative(row.get("dividend_yield_ttm"))

    if pending:
        with ThreadPoolExecutor(
            max_workers=min(8, len(pending))
        ) as pool:
            for sym, value in pool.map(_one, pending):
                if value is not _MISSING:
                    out[sym] = value
    return out


def _ttm_from_longport(
    symbols: list[str], *, refresh: bool = False
) -> dict[str, float | None]:
    """长桥 DividendRatioTtm; 未启用/未登录/失败不出现在结果中.

    与行情链一致: ``use_longport`` 开关控制是否启用; 本次命令已连上长桥
    (``--longport`` 行情刚用过) 时直接复用现有连接, 不额外建连。
    """
    from . import longport

    if not longport.has_context():
        try:
            from . import storage

            enabled = bool(
                storage.load_settings(storage.SETTINGS_PATH).get("use_longport")
            )
        except Exception:  # noqa: BLE001 - 设置读失败按未启用处理
            enabled = False
        if not enabled:
            return {}
    return longport.fetch_dividend_yields(symbols)


def _ttm_from_ibkr(
    symbols: list[str], *, refresh: bool = False
) -> dict[str, float | None]:
    """IBKR generic tick 456; 未连接/未订阅/失败不出现在结果中."""
    from . import ibkr as ibkr_mod

    return ibkr_mod.fetch_dividend_yields(symbols)


def _ttm_from_eodhd(
    symbols: list[str], *, refresh: bool = False
) -> dict[str, float | None]:
    """EODHD Highlights.DividendYield; 仅全球股票域, 无 token/关闭时返回 {}.

    ``refresh=False`` 时若估值快照本身就是 EODHD 兜底产物, 直接复用其中的
    TTM (可能是 None), 不重复消耗 EODHD 调用额度。
    """
    from . import eodhd as eodhd_mod

    if not eodhd_mod.available():
        return {}
    if eodhd_mod.fundamentals_mode() == "off":
        return {}
    targets = [s for s in symbols if eodhd_mod.yahoo_to_eodhd(s)]
    if not targets:
        return {}

    out: dict[str, float | None] = {}
    pending = list(targets)
    if not refresh:
        pending = []
        for sym in targets:
            snap = _cached_valuation_snapshot(sym)
            if snap is not None and snap.source == "eodhd":
                out[sym] = snap.dividend_yield_ttm_pct
            else:
                pending.append(sym)

    def _one(sym: str):
        try:
            data = eodhd_mod.fundamentals(sym)
        except Exception:  # noqa: BLE001 - 单代码失败不阻断其它代码
            return sym, _MISSING
        return sym, _fraction_or_percent(data.get("dividend_yield_ttm"))

    if pending:
        with ThreadPoolExecutor(max_workers=min(4, len(pending))) as pool:
            for sym, value in pool.map(_one, pending):
                if value is not _MISSING:
                    out[sym] = value
    return out


#: TTM 股息率源 → 批量取数函数 (与 source_order quote 链的源 id 对齐)
_TTM_SOURCE_FETCHERS = {
    "yfinance": _ttm_from_yfinance,
    "longport": _ttm_from_longport,
    "ibkr": _ttm_from_ibkr,
    "eodhd": _ttm_from_eodhd,
}


def _dividend_domain(symbol: str) -> str | None:
    """代码所属的股息率源链域 (global/cn); crypto/index 无股息率返回 None."""
    try:
        p = parse(symbol)
    except ValueError:
        return None
    return p.type if p.type in ("global", "cn") else None


#: 能提供 TTM 股息率的源; 其余 quote 源 (akshare_em/akshare_sina 等) 自动跳过
_TTM_SOURCES = frozenset({"yfinance", "longport", "ibkr", "eodhd"})


def _dividend_chain(domain: str) -> list[str]:
    """TTM 股息率源链 = 现有 quote 源链过滤出能提供股息率的源.

    不新增配置项: 用户怎么排「实时行情」, 股息率就按同样的相对顺序执行;
    东财/新浪等没有股息率字段的源自动跳过。这里用与 provider 相同的
    ``source_order.display_order`` 参数 (EODHD quotes/priority 角色), 保证
    未显式配置 source_order 时也与真实行情链一致。
    """
    from . import eodhd as eodhd_mod
    from . import source_order

    try:
        cfg = eodhd_mod.load_config()
        quotes_mode = str(cfg["quotes"]) if eodhd_mod.available(cfg) else "off"
        order = source_order.display_order(
            domain,
            "quote",
            eodhd_quotes=quotes_mode,
            eodhd_priority=str(cfg["priority"]),
        )
    except Exception:  # noqa: BLE001 - 配置读取失败按无 EODHD 角色处理
        order = source_order.display_order(domain, "quote")
    return [source for source in order if source in _TTM_SOURCES]


def _fallback_ttm_yields(
    symbols: list[str],
    *,
    refresh: bool = False,
    skip_sources: set[str] | None = None,
) -> dict[str, float | None]:
    """按用户配置的 TTM 股息率源链取数 → {symbol: pct | None}.

    源链直接复用现有 ``source_order.<domain>.quote`` 顺序, 只过滤出能提供
    股息率的源 (yfinance/longport/ibkr/eodhd):
      global 默认 ibkr → longport → yfinance → eodhd
      cn     默认 longport → yfinance
    东财/新浪快照没有股息率字段, 自动跳过; 它们只参与行情/快照兜底。
    ``skip_sources`` 供单票补值使用 (快照已经试过的源不重复请求)。
    """
    raw_symbols = [
        s for s in dict.fromkeys(str(x).strip() for x in symbols) if s
    ]
    if not raw_symbols:
        return {}

    # 先归一到规范 Yahoo 代码: 源函数/缓存键/域判断全部用规范代码,
    # 最后再按调用方原始输入映射回去 (700.HK 与 0700.HK 不能各查一次)。
    canonical_by_raw: dict[str, str] = {}
    unique: list[str] = []
    for raw in raw_symbols:
        try:
            canonical = parse(raw).yahoo
        except ValueError:
            canonical = raw
        canonical_by_raw[raw] = canonical
        if canonical not in unique:
            unique.append(canonical)

    skip = set(skip_sources or ())
    cache_sig = _source_order_signature()
    source_flags = _ttm_source_config()
    by_domain: dict[str, list[str]] = {}
    results: dict[str, float | None] = {}
    for sym in unique:
        domain = _dividend_domain(sym)
        if domain is None:
            continue
        if not refresh:
            cached = _read_ttm_fallback(sym, sig=cache_sig)
            if cached is not _MISSING:
                results[sym] = cached
                continue
        by_domain.setdefault(domain, []).append(sym)

    attempted: set[str] = set()
    # 某个源明确报错 (网络/限流/可选依赖问题) 的代码: 本轮不写负缓存, 下次重试
    failed: set[str] = set()
    # 源本该覆盖该代码, 但本次没有任何响应 (未登录/未连 Gateway/限流等):
    # 链尚未走完, 不能把「没拿到」写成 6h 否定缓存。
    incomplete: set[str] = set()

    for domain, domain_symbols in by_domain.items():
        pending = list(domain_symbols)
        for source in _dividend_chain(domain):
            if not pending:
                break
            if source in skip:
                continue
            fetcher = _TTM_SOURCE_FETCHERS.get(source)
            if fetcher is None:
                continue
            pending_before = list(pending)
            try:
                values = fetcher(pending_before, refresh=refresh)
            except Exception:  # noqa: BLE001 - 单源异常继续尝试后续源
                failed.update(pending_before)
                continue
            for sym, value in values.items():
                if sym not in pending_before:
                    continue
                attempted.add(sym)
                if value is not None:
                    results[sym] = value
                    _write_ttm_fallback(sym, value, source, sig=cache_sig)
            for sym in pending_before:
                if sym not in values and _ttm_source_applicable(
                    source, sym, source_flags
                ):
                    incomplete.add(sym)
            pending = [s for s in pending if s not in results]
        # 该域链走完后, 已响应但无数据的代码写入负缓存;
        # 若仍有覆盖该代码的源未参与, 保留未命中状态等下一轮重试。
        for sym in pending:
            if (
                sym in attempted
                and sym not in failed
                and sym not in incomplete
            ):
                results[sym] = None
                _write_ttm_fallback(sym, None, "none", sig=cache_sig)

    return {
        raw: results.get(canonical_by_raw[raw]) for raw in raw_symbols
    }


def fetch_dividend_yields(
    symbols: list[str], *, refresh: bool = False, workers: int = 8
) -> dict[str, float | None]:
    """批量取 TTM 股息率 (百分数) → {输入代码: pct | None}.

    源顺序直接复用现有 ``source_order.<domain>.quote`` (设置页「实时行情」),
    只保留能提供股息率的源:
      - 默认 global: ibkr → longport → yfinance → eodhd
      - 默认 cn:     longport → yfinance
    东财/新浪快照没有 TTM 股息率, 因此自动跳过; 快照本身的东财兜底仍由
    ``fetch_snapshot`` 负责。最终仍无数据的标的返回 None, 不抛错。
    结果按源顺序签名缓存 6h (``ttm_yield_fallback:``), 用户调整行情源顺序
    后缓存自动失效; 源不可用/报错时不写负缓存。
    """
    unique = [
        s for s in dict.fromkeys(str(x).strip() for x in symbols) if s
    ]
    if not unique:
        return {}
    return _fallback_ttm_yields(unique, refresh=refresh)


def fill_ttm_yield(
    symbol: str, snap: ValuationSnapshot, *, refresh: bool = False
) -> ValuationSnapshot:
    """快照缺少 TTM 股息率时按用户源链补值 (基本面页/CLI 单票用).

    与批量取数共用 ``ttm_yield_fallback`` 缓存; 不会重新拉取快照本体。
    快照刚由 ``fetch_snapshot`` 生成, yfinance 已经试过, 故跳过 yfinance
    (若快照本身来自 EODHD, EODHD 也跳过), 只走剩余兜底源。
    """
    if snap.dividend_yield_ttm_pct is not None:
        return snap
    try:
        p = parse(normalize(symbol))
    except ValueError:
        return snap
    skip = {"yfinance"}
    if snap.source == "eodhd":
        skip.add("eodhd")
    fallback = _fallback_ttm_yields(
        [p.yahoo], refresh=refresh, skip_sources=skip
    )
    value = fallback.get(p.yahoo)
    return replace(snap, dividend_yield_ttm_pct=value) if value is not None else snap


def clear_cache() -> None:
    """清空最新估值快照的进程内缓存与 TTM 兜底缓存 (手动刷新/测试)."""
    with _snapshot_lock:
        _snapshot_cache.clear()
    # 兜底缓存是磁盘态; 显式刷新时一并清掉, 否则 TTM 仍会命中 6h 旧值
    cache_mod.clear_json_cache(_TTM_FALLBACK_KEY)


def history_supported(symbol: str) -> bool:
    """该代码是否有历史 PE/PB 数据 (百度股市通覆盖 A/BJ/HK/US)."""
    try:
        return parse(normalize(symbol)).market in _HISTORY_MARKETS
    except ValueError:
        return False


def _baidu_request(
    symbol: str, metric: str, months: int
) -> tuple[object, str, str, str]:
    """(akshare 函数, 查询代码, 指标名, 周期) —— 便于测试替换/校验."""
    p = parse(normalize(symbol))
    if p.market not in _HISTORY_MARKETS:
        raise ValueError(f"{p.yahoo}: 历史估值暂只支持 A股/港股/美股")
    indicator = METRIC_INDICATORS.get(metric)
    if indicator is None:
        raise ValueError(f"未知估值指标: {metric}")

    if p.market in (Market.CN, Market.BJ):
        code = p.yahoo.split(".")[0]
        fn_name = "stock_zh_valuation_baidu"
    elif p.market is Market.HK:
        code = p.ak_code or ""
        if not code:
            raise ValueError(f"{p.yahoo}: 无法识别港股代码")
        fn_name = "stock_hk_valuation_baidu"
    else:
        code = p.yahoo
        fn_name = "stock_us_valuation_baidu"

    if months <= 12:
        period = "近一年"
    elif months <= 36:
        period = "近三年"
    elif p.market in (Market.CN, Market.BJ):
        period = "近五年" if months <= 60 else ("近十年" if months <= 120 else "全部")
    else:
        # 港股/美股百度只提供近一年/近三年/全部
        period = "全部"
    return fn_name, code, indicator, period


def _clean_history(df: pd.DataFrame | None, months: int) -> pd.DataFrame:
    """百度估值表 → 干净 (date, value) 两列, 按月份截断."""
    cols = ["date", "value"]
    if df is None or df.empty:
        return pd.DataFrame(columns=cols)
    date_col = _column(df, "date", "日期")
    value_col = _column(df, "value", "数值", "指标值")
    if not date_col or not value_col:
        return pd.DataFrame(columns=cols)
    out = pd.DataFrame(
        {
            "date": pd.to_datetime(df[date_col], errors="coerce"),
            "value": pd.to_numeric(df[value_col], errors="coerce"),
        }
    )
    out = out.dropna(subset=["date", "value"])
    # PE/PB 非正数没有估值含义 (亏损/负净资产), 不进入曲线与分位
    out = out[out["value"] > 0]
    out = out[out["value"].map(lambda v: math.isfinite(float(v)))]
    if out.empty:
        return pd.DataFrame(columns=cols)
    cutoff = pd.Timestamp.today().normalize() - pd.DateOffset(months=int(months))
    out = out[out["date"] >= cutoff]
    out = out.sort_values("date", kind="stable").drop_duplicates(
        subset="date", keep="last"
    )
    return out.reset_index(drop=True)


def fetch_history(
    symbol: str, metric: str = METRIC_PE, months: int = 36, *, refresh: bool = False
) -> pd.DataFrame:
    """历史 PE/PB 曲线 → DataFrame(date, value).

    百度股市通按「近一年/近三年/…」返回日频数据, 再按 months 精确截断;
    结果写通用序列缓存 (6h)。market/指标不支持或接口无数据时抛 RuntimeError
    (页面捕获后提示, 不影响当前估值快照)。
    """
    if metric not in METRIC_LABELS:
        raise ValueError(f"未知估值指标: {metric}")
    p = parse(normalize(symbol))
    fn_name, code, indicator, period = _baidu_request(p.yahoo, metric, months)
    key = f"valuation:{p.yahoo}:{metric}:{months}"
    if not refresh:
        hit = cache_mod.get_series_cached(key, ttl=_HISTORY_TTL)
        if hit is not None and not hit.empty:
            return hit.rename(columns={"close": "value"})

    from .ah_premium import _ak

    ak = _ak()  # 冷启动放在计时区外
    fn = getattr(ak, fn_name, None)
    if fn is None:
        raise RuntimeError(f"当前 akshare 版本缺少 {fn_name}")
    raw = with_timeout(
        fn,
        _HISTORY_TIMEOUT,
        symbol=code,
        indicator=indicator,
        period=period,
    )
    df = _clean_history(raw, months)
    if df.empty:
        raise RuntimeError(f"{p.yahoo}: 百度估值无 {METRIC_LABELS[metric]} 历史数据")
    cache_mod.set_series_cached(key, df.rename(columns={"value": "close"}))
    return df


def summarize_history(df: pd.DataFrame, value_col: str = "value") -> dict:
    """历史估值摘要 (最新/均值/中位数/高低点/分位)."""
    if df is None or df.empty or value_col not in df.columns:
        return {}
    d = df.dropna(subset=[value_col]).sort_values("date")
    if d.empty:
        return {}
    vals = d[value_col].astype(float)
    last = d.iloc[-1]
    first = d.iloc[0]
    high_idx = vals.idxmax()
    low_idx = vals.idxmin()

    def _date(i) -> str:
        return pd.Timestamp(d.loc[i, "date"]).strftime("%Y-%m-%d")

    latest = float(last[value_col])
    return {
        "bars": int(len(d)),
        "first_date": pd.Timestamp(first["date"]).strftime("%Y-%m-%d"),
        "last_date": pd.Timestamp(last["date"]).strftime("%Y-%m-%d"),
        "latest": latest,
        "first": float(first[value_col]),
        "change": latest - float(first[value_col]),
        "mean": float(vals.mean()),
        "median": float(vals.median()),
        "high": float(vals.max()),
        "high_date": _date(high_idx),
        "low": float(vals.min()),
        "low_date": _date(low_idx),
        "percentile": float((vals <= latest).mean() * 100.0),
    }
