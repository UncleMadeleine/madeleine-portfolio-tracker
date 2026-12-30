"""加密货币 provider: 完全独立走加密货币 API, 不与股票数据源混用.

优先 Binance 公开 REST API (spot, 无需 key), 失败降级 Gate.io 现货
(免 key, 覆盖 OKB 等 Binance 未上线币种), 再降级 Hyperliquid 永续合约价
(仅 USD 系计价代码, markPx 与现货价存在基差), 最后降级 yfinance 直连
(批量 quote 对 crypto 缺 last_price, 必须直连).
代码规范: BASE-QUOTE (BTC-USD / ETH-USDT), 计价货币见 symbols._CRYPTO_QUOTES。
"""

from __future__ import annotations

import json
import math
import threading
import time
from dataclasses import replace

import pandas as pd

from .. import yahoo_data
from ..deps import requests as _requests
from ..source_order import CRYPTO_SOURCE_PREFERS
from ..symbols import ParsedSymbol, valuation_currency
from ..util import finite_float as _finite_opt
from ..util import prune_ttl_cache
from .base import Provider, Quote, SymbolEntry, ordered_sources
from .stock_yahoo import _yahoo_quote, yahoo_history

_BINANCE_HOSTS = ("https://api.binance.com", "https://data-api.binance.vision")
_HTTP_TIMEOUT = 8.0

_KLINES_LIMIT = 1000
# Gate.io candlesticks 单请求数据点硬上限 (超出直接 HTTP 400, 与 limit 无关)
_GATE_MAX_POINTS = 1000

# 加密货币域可选数据源 (settings crypto_source / CLI --crypto-source):
# auto = 默认链 (Binance→Gate.io→Hyperliquid→yfinance), 其余把指定源前置,
# 链内其余源按默认相对顺序兜底。索引与下方两个源链构造顺序一致 (单一定义点).
# 源偏好 → 源链中的位置索引; 从 source_order.CRYPTO_SOURCE_PREFERS 派生
# (唯一权威顺序), 新增数据源只改 source_order 一处。
# gate.io 为 gate 的常见别名 (双写, 与 storage 一致)
_CRYPTO_SOURCE_INDEX = {
    src: i for i, src in enumerate(s for s in CRYPTO_SOURCE_PREFERS if s != "auto")
}
_CRYPTO_SOURCE_INDEX["gate.io"] = _CRYPTO_SOURCE_INDEX["gate"]

# 实时行情进程内缓存: 短 TTL, 批量混查同币对时合并请求
_spot_ttl = 5.0
_spot_cache: dict[str, tuple[float, dict]] = {}
_spot_lock = threading.Lock()
_spot_inflight: dict[str, threading.Lock] = {}  # per-pair 并发首拉去重

# Hyperliquid 永续合约 (第二数据源): 公开 info 端点免鉴权, 仅覆盖 USD 系计价代码。
# HL 现货交易对为 @N/UBTC 等包装命名, 无法稳定映射, 故只用 perp (BTC/ETH 裸名)。
_HL_URL = "https://api.hyperliquid.xyz/info"

# Gate.io 现货 (第三数据源): 公开 REST 免 key, 交易对 BASE_QUOTE (OKB_USDT),
# 覆盖 Binance 未上线的币种 (如 OKB/平台币); 境内网络可达性好于 OKX/CMC 等。
_GATE_HOST = "https://api.gateio.ws"


def _hl_usd_quote(quote: str) -> bool:
    """该计价货币可否用 HL 永续价近似 (USD 系: USD/USDT/USDC/FDUSD 等)."""
    return quote.upper() in {"USD", "USDT", "USDC", "FDUSD", "TUSD", "BUSD", "DAI"}


def _hl_post(payload: dict):
    req = _requests()
    r = req.post(_HL_URL, json=payload, timeout=_HTTP_TIMEOUT)
    if r.status_code != 200:
        raise RuntimeError(f"Hyperliquid {r.status_code}: {r.text[:120]}")
    return r.json()


# 流动性质押/包装代币没有独立主流交易所行情时, 用底层主币价格代理 (与
# wallet_nav._PRICE_ALIASES 同口径): 1 枚 LST 按约 1 枚底层币估值, 好过
# 导入后每轮报行情缺失.
_PRICE_PROXY_BASES = {
    "JITOSOL": "SOL",
    "JUPSOL": "SOL",
    "MSOL": "SOL",
    "BNSOL": "SOL",
    "SSOL": "SOL",
}


def _price_base(p: ParsedSymbol) -> str:
    """取计价主币 (流动性质押代币代理到底层币), 无 base 抛 ValueError."""
    base, _, _ = p.yahoo.rpartition("-")
    if not base:
        raise ValueError(f"{p.yahoo}: 无效代码")
    upper = base.upper()
    return _PRICE_PROXY_BASES.get(upper, upper)


def _hl_coin(p: ParsedSymbol) -> str:
    """BTC-USD → HL 永续币种名; 非法代码或 HL 不该接管的计价货币抛 ValueError."""
    _, _, quote = p.yahoo.rpartition("-")
    if not _hl_usd_quote(quote):
        raise ValueError(f"{p.yahoo}: 计价货币 {quote} 非 USD 系, 不适用 Hyperliquid")
    return _price_base(p)


def _hl_quote(p: ParsedSymbol) -> Quote:
    """HL 永续行情: 单次 metaAndAssetCtxs 取 markPx 现价 + prevDayPx 昨收."""
    coin = _hl_coin(p)
    meta, ctxs = _hl_post({"type": "metaAndAssetCtxs"})
    ctx = next(
        (c for a, c in zip(meta.get("universe", []), ctxs) if a.get("name") == coin),
        None,
    )
    if ctx is None:
        raise RuntimeError(f"{coin}: Hyperliquid 永续无此币种")
    price = float(ctx.get("markPx") or 0)
    if not math.isfinite(price) or price <= 0:
        raise RuntimeError(f"{coin}: Hyperliquid 无有效最新价")
    prev = _finite_opt(ctx.get("prevDayPx"))
    if prev is not None and prev <= 0:
        prev = None
    chg = (price / prev - 1) * 100 if prev else None
    return Quote(
        symbol=p.yahoo,
        name=f"{coin} (HL perp)",
        price=price,
        prev_close=prev,
        change_pct=chg,
        currency=p.currency,
        source="hyperliquid",
    )


def _hl_history(p: ParsedSymbol, start_date: str, end_date: str | None) -> pd.DataFrame:
    """HL 永续 1d candleSnapshot → date/open/high/low/close/volume (升序)."""
    coin = _hl_coin(p)
    start_ms = int(pd.Timestamp(start_date, tz="UTC").timestamp() * 1000)
    end_ms = (
        int(pd.Timestamp(end_date, tz="UTC").timestamp() * 1000 + 86_399_000)
        if end_date
        else int(time.time() * 1000)
    )
    bars = _hl_post(
        {
            "type": "candleSnapshot",
            "req": {
                "coin": coin,
                "interval": "1d",
                "startTime": start_ms,
                "endTime": end_ms,
            },
        }
    )
    rows = [
        {
            "date": pd.Timestamp(int(b["t"]), unit="ms", tz="UTC").date(),
            "open": float(b["o"]),
            "high": float(b["h"]),
            "low": float(b["l"]),
            "close": float(b["c"]),
            "volume": float(b["v"]),
        }
        for b in bars
    ]
    df = pd.DataFrame(rows)
    if df.empty:
        raise RuntimeError(f"{coin}: Hyperliquid 无历史K线")
    df["date"] = pd.to_datetime(df["date"])
    return df


_PAIR_QUOTE_ALIASES = {"USD": "USDT", "USDT": "USDT", "USDC": "USDC", "BUSD": "BUSD"}


def _pair_parts(p: ParsedSymbol) -> tuple[str, str]:
    """BTC-USD → (BASE, QUOTE) 大写形态 (USD 统一映射为 USDT)."""
    _, _, quote = p.yahoo.rpartition("-")
    return _price_base(p), _PAIR_QUOTE_ALIASES.get(quote.upper(), quote.upper())


def binance_pair(p: ParsedSymbol) -> str:
    """BTC-USD → BTCUSDT 形态的 Binance 交易对符号."""
    base, quote = _pair_parts(p)
    return f"{base}{quote}"


def gate_pair(p: ParsedSymbol) -> str:
    """BTC-USD → BTC_USDT 形态的 Gate.io 现货交易对 (计价货币映射与 binance_pair 一致)."""
    base, quote = _pair_parts(p)
    return f"{base}_{quote}"


def _gate_get(path: str, params: dict | None = None):
    req = _requests()
    r = req.get(f"{_GATE_HOST}{path}", params=params, timeout=_HTTP_TIMEOUT)
    if r.status_code != 200:
        raise RuntimeError(f"Gate.io {r.status_code}: {r.text[:120]}")
    try:
        return r.json()
    except (json.JSONDecodeError, ValueError) as e:
        raise RuntimeError("Gate.io 返回非 JSON") from e


def _get(path: str, params: dict | None = None):
    req = _requests()
    last_err: Exception | None = None
    for host in _BINANCE_HOSTS:
        try:
            r = req.get(f"{host}{path}", params=params, timeout=_HTTP_TIMEOUT)
            if r.status_code == 200:
                try:
                    return r.json()
                except (json.JSONDecodeError, ValueError):
                    last_err = RuntimeError(
                        f"Binance {host} 返回非 JSON (状态码 200 但内容异常)"
                    )
                    continue
            last_err = RuntimeError(f"Binance {r.status_code}: {r.text[:120]}")
        except Exception as e:  # noqa: BLE001 - 尝试下一个域名
            last_err = e
    raise RuntimeError(f"Binance API 不可达 ({last_err})")


# ---------- 实时行情 ----------


def _binance_spot_raw(pair: str) -> dict:
    """24hr ticker (含 lastPrice/prevClosePrice/priceChangePercent).

    同币对并发首拉以 per-key 锁去重 (BTC-USD 与 BTC-USDT 映射同一 pair,
    8 个回退线程同时处理时只发一次请求); 只在解析出有效价格后才写缓存,
    坏响应 (lastPrice<=0/缺失) 不占 TTL, 不会把错误连播 5 秒。
    """
    now = time.time()
    hit = _spot_cache.get(pair)
    if hit and now - hit[0] < _spot_ttl:
        return hit[1]
    with _spot_lock:
        gate = _spot_inflight.setdefault(pair, threading.Lock())
    acquired = gate.acquire(blocking=False)
    try:
        if acquired:  # 本线程负责拉取; 其它线程等拉取方写回缓存后读结果
            d = _get("/api/v3/ticker/24hr", {"symbol": pair})
            try:
                last = float(d.get("lastPrice") or 0)
            except (TypeError, ValueError):
                last = float("nan")
            if math.isfinite(last) and last > 0:
                ts = time.time()
                with _spot_lock:
                    _spot_cache[pair] = (ts, d)
                    prune_ttl_cache(
                        _spot_cache, _spot_ttl, now=ts, maxsize=2048
                    )
            return d
        gate.acquire()
        gate.release()  # 拉取方已 pop 此 gate: 立即释放, 不留持有者
    finally:
        if acquired:
            with _spot_lock:
                if _spot_inflight.get(pair) is gate:
                    _spot_inflight.pop(pair, None)
            gate.release()
    # 未获 gate: 拉取方已完成, 重读缓存; 仍未命中 (失败/坏响应) 则自发请求
    now = time.time()
    hit = _spot_cache.get(pair)
    if hit and now - hit[0] < _spot_ttl:
        return hit[1]
    return _get("/api/v3/ticker/24hr", {"symbol": pair})


def _binance_spot_batch(parsed: list[ParsedSymbol]) -> None:
    """一次 v3/ticker/24hr 批量请求预热 _spot_cache (失败静默走逐代码链).

    Binance 支持 ``symbols=["BTCUSDT","ETHUSDT"]`` 一次返回多币对; 7 个币对
    从 7 个请求降为 1 个, 加密域一轮等待从 ~3.6s 降到 ~1s。
    """
    now = time.time()
    pairs: list[str] = []
    with _spot_lock:
        for p in parsed:
            pair = binance_pair(p)
            hit = _spot_cache.get(pair)
            if pair not in pairs and not (hit and now - hit[0] < _spot_ttl):
                pairs.append(pair)
    if not pairs:
        return
    try:
        data = _get(
            "/api/v3/ticker/24hr",
            {"symbols": json.dumps(pairs, separators=(",", ":"))},
        )
    except Exception:  # noqa: BLE001 - 批量优化失败不影响逐代码降级链
        return
    if not isinstance(data, list):
        return
    ts = time.time()
    with _spot_lock:
        for row in data:
            pair = str(row.get("symbol") or "")
            try:
                last = float(row.get("lastPrice") or 0)
            except (TypeError, ValueError):
                continue
            if pair and math.isfinite(last) and last > 0:
                _spot_cache[pair] = (ts, row)
        prune_ttl_cache(_spot_cache, _spot_ttl, now=ts, maxsize=2048)


def _binance_quote(p: ParsedSymbol) -> Quote:
    pair = binance_pair(p)
    d = _binance_spot_raw(pair)
    price = float(d["lastPrice"])
    if not math.isfinite(price) or price <= 0:
        raise RuntimeError(f"{pair}: Binance 无有效最新价")
    prev = _finite_opt(d.get("prevClosePrice"))
    if prev is not None and prev <= 0:
        prev = None
    chg = _finite_opt(d.get("priceChangePercent"))
    if chg is None and prev:
        chg = _finite_opt((price / prev - 1) * 100)
    return Quote(
        symbol=p.yahoo,
        name=pair,
        price=price,
        prev_close=prev,
        change_pct=chg,
        currency=p.currency,
        source="binance",
    )


def _gate_quote(p: ParsedSymbol) -> Quote:
    pair = gate_pair(p)
    data = _gate_get("/api/v4/spot/tickers", {"currency_pair": pair})
    d = data[0] if isinstance(data, list) and data else None
    if not d:
        raise RuntimeError(f"{pair}: Gate.io 无此交易对")
    price = float(d.get("last") or 0)
    if not math.isfinite(price) or price <= 0:
        raise RuntimeError(f"{pair}: Gate.io 无有效最新价")
    chg = _finite_opt(d.get("change_percentage"))
    prev = (
        _finite_opt(price / (1 + chg / 100))
        if chg is not None and chg != -100
        else None
    )
    if prev is not None and prev <= 0:
        prev = None
    return Quote(
        symbol=p.yahoo,
        name=pair,
        price=price,
        prev_close=prev,
        change_pct=chg,
        currency=p.currency,
        source="gate.io",
    )


def _yahoo_crypto_symbol(p: ParsedSymbol) -> str:
    """稳定币计价 → Yahoo 可识别的 USD 对 (BTC-USDT → BTC-USD).

    Yahoo v7 只有 BTC-USD, 没有 BTC-USDT; 直接查后者的结果是空报价。
    估值口径本就把 USDT/USDC 等当 USD, 换符号不改变币种语义。
    流动性质押代币 (如 SSOL) 无独立 Yahoo 行情时按底层 SOL-USD 代理。
    """
    base, sep, quote = p.yahoo.partition("-")
    target_base = _price_base(p) if base else base
    if sep and quote and (
        target_base != base.upper()
        or (quote != "USD" and valuation_currency(quote) == "USD")
    ):
        return f"{target_base}-USD"
    return p.yahoo


def _yf_quote(p: ParsedSymbol) -> Quote:
    """yfinance/Yahoo v7 降级: 与股票同一套 v7 报价解析.

    原实现走 ``Ticker.fast_info``: 对 crypto 会额外拉 1y 历史, 且在部分网络
    下抛 ``'exchangeTimezoneName'`` (本次排障中 7 个币对因此失败并拖慢 109s)。
    v7 quote 一次请求即可, 同时复用 yfinance 的限流熔断与币种归一。
    """
    target = _yahoo_crypto_symbol(p)
    q = _yahoo_quote(p if target == p.yahoo else replace(p, yahoo=target))
    # 对外仍保留用户原始代码 (BTC-USDT) 与估值币种 (USD)
    q.symbol = p.yahoo
    q.currency = p.currency
    return q


# ---------- 历史K线 ----------


def _binance_history(
    p: ParsedSymbol, start_date: str, end_date: str | None
) -> pd.DataFrame:
    """Binance 1d klines → date/open/high/low/close/volume (升序)."""
    pair = binance_pair(p)
    # 加密历史不可能早于 2009 (BTC 创世); 更早的 start 既无数据, 也会让
    # Binance 因负时间戳直接 HTTP 400 (months 很大时出现过)
    start_ms = max(
        int(pd.Timestamp(start_date, tz="UTC").timestamp() * 1000),
        int(pd.Timestamp("2009-01-01", tz="UTC").timestamp() * 1000),
    )
    end_ms = (
        int(pd.Timestamp(end_date, tz="UTC").timestamp() * 1000 + 86_399_000)
        if end_date
        else int(time.time() * 1000)
    )
    rows: list[dict] = []
    cursor = start_ms
    while cursor < end_ms:
        batch = _get(
            "/api/v3/klines",
            {
                "symbol": pair,
                "interval": "1d",
                "startTime": cursor,
                "endTime": end_ms,
                "limit": _KLINES_LIMIT,
            },
        )
        if not batch:
            break
        for k in batch:
            rows.append(
                {
                    "date": pd.Timestamp(k[0], unit="ms", tz="UTC").date(),
                    "open": float(k[1]),
                    "high": float(k[2]),
                    "low": float(k[3]),
                    "close": float(k[4]),
                    "volume": float(k[5]),
                }
            )
        cursor = int(batch[-1][0]) + 86_400_000
        if len(batch) < _KLINES_LIMIT:
            break
    df = pd.DataFrame(rows)
    if df.empty:
        raise RuntimeError(f"{pair}: Binance 无历史K线")
    df["date"] = pd.to_datetime(df["date"])
    return df


def _gate_history(
    p: ParsedSymbol, start_date: str, end_date: str | None
) -> pd.DataFrame:
    """Gate.io 1d candlesticks → date/open/high/low/close/volume (升序).

    candlesticks 行格式 [ts, quote_vol, close, high, low, open, base_vol, complete],
    时间升序; from/to 为秒级时间戳。单请求数据点有硬上限 (1000, 与 limit
    参数无关, 超出直接 HTTP 400 "Candlestick range too broad"), 因此按上限
    截断单次窗口、用游标翻页拼全区间。
    """
    pair = gate_pair(p)
    start_ts = max(
        int(pd.Timestamp(start_date, tz="UTC").timestamp()),
        int(pd.Timestamp("2009-01-01", tz="UTC").timestamp()),
    )
    end_ts = (
        int(pd.Timestamp(end_date, tz="UTC").timestamp()) + 86_399
        if end_date
        else int(time.time())
    )
    rows: list[dict] = []
    cursor = start_ts
    while cursor < end_ts:
        # 单次窗口截到上限以内: 直接带全区间 [start, end] 会被 Gate.io 400
        # 拒绝 (实测 1000 天即失败), 翻页逻辑永远跑不到第二次
        page_to = min(end_ts, cursor + (_GATE_MAX_POINTS - 1) * 86_400)
        batch = _gate_get(
            "/api/v4/spot/candlesticks",
            {
                "currency_pair": pair,
                "interval": "1d",
                "from": cursor,
                "to": page_to,
                "limit": _KLINES_LIMIT,
            },
        )
        if not batch:
            # 空窗口不等于"没有更多数据": 请求区间可能整段早于上市日
            # (months 很大 / 币上线较晚), 推进窗口继续找, 直到覆盖 end。
            if page_to >= end_ts:
                break
            cursor = page_to + 1
            continue
        for k in batch:
            rows.append(
                {
                    "date": pd.Timestamp(int(k[0]), unit="s", tz="UTC").date(),
                    "open": float(k[5]),
                    "high": float(k[3]),
                    "low": float(k[4]),
                    "close": float(k[2]),
                    "volume": float(k[6]),
                }
            )
        # 按窗口推进而不是按「本页是否满 1000 根」判断结束: 窗口首段早于
        # 上市日时本页天然不满, 提前 break 会把上市日之后的数据整段截掉
        # (SUI 从 2021 起查只拿到 413 根、停在 2024-06)。
        cursor = max(int(batch[-1][0]) + 86_400, page_to + 1)
        if page_to >= end_ts:
            break
    df = pd.DataFrame(rows)
    if df.empty:
        raise RuntimeError(f"{pair}: Gate.io 无历史K线")
    df["date"] = pd.to_datetime(df["date"])
    return df


def _yf_history(p: ParsedSymbol, start_date: str, end_date: str | None) -> pd.DataFrame:
    """yfinance 历史降级: Yahoo 日线同样支持 crypto 对.

    与 _yf_quote 一样把稳定币计价对映射到 *_USD (BTC-USDT → BTC-USD):
    Yahoo 没有 BTC-USDT 行情, 直接查会让最后一个兜底源也失败。
    """
    return yahoo_history(_yahoo_crypto_symbol(p), start_date, end_date)


class CryptoProvider(Provider):
    """加密货币域: Binance 优先, Gate.io 现货次之, Hyperliquid 永续再次 (仅USD系计价), yfinance 兜底; 与股票数据源完全隔离."""

    name = "crypto"

    def quote_sources(
        self, p: ParsedSymbol, prefer_first: str | bool = False
    ) -> list:
        """行情源链; prefer_first 传 crypto 源偏好 (settings/CLI), 指定源前置."""
        from .. import source_order as so

        source = prefer_first if isinstance(prefer_first, str) else "auto"
        return ordered_sources(
            so.display_order("crypto", "quote", crypto_source=source),
            {
                "binance": _binance_quote,
                "gate": _gate_quote,
                "hyperliquid": _hl_quote,
                "yfinance": _yf_quote,
            },
        )

    def history_sources(
        self,
        p: ParsedSymbol,
        start_date: str,
        end_date: str | None,
        prefer_first: str | bool = False,
    ) -> list:
        """历史源链; prefer_first 语义同 quote_sources (str=偏好, bool=忽略)."""
        from .. import source_order as so

        source = prefer_first if isinstance(prefer_first, str) else "auto"
        funcs = {
            "binance": lambda: _binance_history(p, start_date, end_date),
            "gate": lambda: _gate_history(p, start_date, end_date),
            "hyperliquid": lambda: _hl_history(p, start_date, end_date),
            "yfinance": lambda: _yf_history(p, start_date, end_date),
        }
        return ordered_sources(
            so.display_order("crypto", "history", crypto_source=source), funcs
        )

    def search(self, query: str, limit: int = 10) -> list[SymbolEntry]:
        """加密域搜索: yfinance Search (CRYPTOCURRENCY 结果), 代码与名称模糊均可。

        返回的 symbol 本身就是 Yahoo 规范 (BTC-USD), 与本域行情链路一致;
        无本地目录、无缓存快照 — 纯在线搜索接口的封装与归一化。
        """
        q = query.strip()
        if not q:
            return []
        try:
            import yfinance as yf

            s = yf.Search(q, max_results=limit * 3, news_count=0, timeout=8)
            quotes = s.quotes or []
        except Exception:
            return []
        finally:
            # Search → YfData.cache_get 会缓存携带 curl 句柄的 Response。
            yahoo_data.reset_yfinance_response_cache()
        out: list[SymbolEntry] = []
        seen: set[str] = set()
        for row in quotes:
            if row.get("quoteType") != "CRYPTOCURRENCY":
                continue
            code = str(row.get("symbol") or "").strip().upper()
            name = str(row.get("shortname") or row.get("longname") or "").strip()
            if not code or code in seen:
                continue
            seen.add(code)
            out.append(SymbolEntry(code, name or code, "加密货币", "crypto"))
            if len(out) >= limit:
                break
        return out
