"""行情路由离线测试: 加密货币与股票混查时的分流与降级 (provider 层)."""

import pandas as pd
import pytest

from tracker.providers import crypto as crypto_mod
from tracker.providers.base import Quote, resolve
from tracker.providers.orchestration import get_quotes
from tracker.symbols import Market, parse


def _q(sym, price, ccy="USD", name=None):
    return Quote(
        symbol=sym,
        name=name or sym,
        price=price,
        prev_close=price,
        change_pct=0.0,
        currency=ccy,
    )


@pytest.fixture(autouse=True)
def _isolate_cache(monkeypatch, tmp_path):
    """每个测试用临时 DB 隔离, 并清掉 get_quotes 的缓存命中路径."""
    monkeypatch.setattr("tracker.cache.CACHE_DB", tmp_path / "test_quotes_cache.db")
    import tracker.cache as cache_mod

    cache_mod._ensure_db()
    import tracker.providers.orchestration as orch

    orch._neg_cache.clear()  # 进程内负缓存不随 DB 隔离, 防跨测试泄漏
    monkeypatch.setattr(orch.cache_mod, "get_cached", lambda syms, ttl=300: {})
    monkeypatch.setattr(orch.cache_mod, "set_cached", lambda q: None)


def test_ak_quote_secid_market_segment():
    """东财 secid 市场段: 沪段 1 (含 900xxx B股/688 科创), 深段 0 (含 200xxx
    B股/300 创业板), 北交所 0 段, 港股 116 段 + 5 位代码。

    按代码首位判会错: 900xxx (沪B) 与 300xxx (创业板) 首位都非 6, 但东财把
    900xxx 归在上海段 1 —— 必须按交易所后缀判。
    """
    from tracker.providers import stock_akshare as gs
    from tracker.symbols import parse

    cases = {
        "600519.SS": "1.600519",  # 沪市主板
        "688981.SS": "1.688981",  # 科创板
        "900901.SS": "1.900901",  # 沪 B (上海段, 不是 0)
        "000001.SZ": "0.000001",  # 深市主板
        "300750.SZ": "0.300750",  # 创业板
        "200596.SZ": "0.200596",  # 深 B
        "830799.BJ": "0.830799",  # 北交所
        "920819.BJ": "0.920819",  # 北交所新股号段
        "0700.HK": "116.00700",  # 港股 4 位补零到 5 位
        "82318.HK": "116.82318",  # 港股人民币柜台 5 位
    }
    for sym, want in cases.items():
        assert gs._ak_secid(parse(sym)) == want, sym


def test_ak_quote_raw_single_flight_and_failure_placeholder(monkeypatch):
    """单代码行情: 并发首拉只发一次请求; 失败写短 TTL 占位 (不反复打东财)."""
    import time

    import tracker.providers.stock_akshare as gs
    from tracker.symbols import parse

    calls = {"n": 0, "fail": 0}

    def fake_fetch(secid):
        calls["n"] += 1
        return {"f43": 1500.0}

    monkeypatch.setattr(gs, "_ak_quote_fetch", fake_fetch)
    monkeypatch.setattr(gs, "_ak_quote_cache", {})
    p = parse("600519.SS")
    assert gs._ak_quote_raw(p) == {"f43": 1500.0}
    assert gs._ak_quote_raw(p) == {"f43": 1500.0}  # TTL 内命中缓存
    assert calls["n"] == 1

    # 失败 → None + 占位: TTL 内不再发请求 (占位 TTL 远小于成功 TTL)
    def failing_fetch(secid):
        calls["fail"] += 1
        return None

    monkeypatch.setattr(gs, "_ak_quote_fetch", failing_fetch)
    monkeypatch.setattr(gs, "_ak_quote_cache", {})
    assert gs._ak_quote_raw(p) is None
    assert gs._ak_quote_raw(p) is None
    assert calls["fail"] == 1  # 占位命中, 没有新增请求
    # 占位过期后恢复重试
    monkeypatch.setattr(
        gs, "_ak_quote_cache", {"1.600519": (time.time() - 999, None)}
    )
    gs._ak_quote_raw(p)
    assert calls["fail"] == 2


def test_get_quotes_mixed_crypto_and_stocks_split_routing(monkeypatch):
    """混合查询: crypto 走本域 provider 逐个取, 股票走批量; 两域互不干扰."""
    import tracker.providers.orchestration as orch

    batch_called, crypto_fetched = [], []

    def fake_batch(parsed):
        batch_called.extend(p.yahoo for p in parsed)
        return {"AAPL": _q("AAPL", 150.0), "0700.HK": _q("0700.HK", 330.0, ccy="HKD")}

    def fake_crypto_quote(p):
        crypto_fetched.append(p.yahoo)
        return _q(p.yahoo, 60000.0)

    monkeypatch.setattr(orch, "_yahoo_batch", fake_batch)
    monkeypatch.setattr(crypto_mod, "_binance_quote", fake_crypto_quote)

    quotes, errors, notes = get_quotes(["AAPL", "0700.HK", "BTC-USD", "ETH-USD"])

    assert errors == {} and notes == []
    assert set(quotes) == {"AAPL", "0700.HK", "BTC-USD", "ETH-USD"}
    # crypto 不进股票批量管道
    assert "BTC-USD" not in batch_called and "ETH-USD" not in batch_called
    assert set(crypto_fetched) == {"BTC-USD", "ETH-USD"}
    assert quotes["BTC-USD"].price == 60000.0


def test_get_quotes_crypto_failure_does_not_block_stocks(monkeypatch):
    """crypto 数据源失败只记 errors, 股票批量照常返回."""
    import tracker.providers.orchestration as orch

    def fake_batch(parsed):
        return {"AAPL": _q("AAPL", 150.0)}

    def failing_crypto(p):
        raise RuntimeError(f"{p.yahoo}: Binance 无有效最新价")

    monkeypatch.setattr(orch, "_yahoo_batch", fake_batch)
    monkeypatch.setattr(crypto_mod, "_binance_quote", failing_crypto)
    monkeypatch.setattr(crypto_mod, "_hl_quote", failing_crypto)
    monkeypatch.setattr(crypto_mod, "_yf_quote", failing_crypto)

    quotes, errors, notes = get_quotes(["AAPL", "BTC-USD"])

    assert quotes["AAPL"].price == 150.0
    assert "BTC-USD" in errors and "Binance" in errors["BTC-USD"]


def test_crypto_domain_routing_and_suffixes():
    """三域代码互不冲突: 裸代码/点后缀=股票, 连字符计价货币=加密货币."""
    assert resolve(parse("AAPL").market).name == "global"
    assert resolve(parse("0700.HK").market).name == "global"
    assert resolve(parse("600519.SS").market).name == "cn"
    assert resolve(parse("200012.SZ").market).name == "cn"  # B股同属 CN 域
    assert resolve(parse("BTC-USD").market).name == "crypto"
    # 新加坡 (SGX) / 巴西 (B3) 均属 global 股市场 (resolve 不得因市场枚举遗漏而抛错)
    assert resolve(parse("D05.SI").market).name == "global"
    assert resolve(parse("PETR4.SA").market).name == "global"
    assert parse("BTC-USD").market is Market.CRYPTO
    assert parse("FOO-USD").market is Market.CRYPTO  # 连字符+法币 → crypto 域
    # 同一字符串不会同时映射两个域: AAPL 是美股, 不是 crypto
    assert parse("AAPL").market is Market.US


def test_crypto_quote_route_binance_first():
    """crypto 源链固定 Binance → Gate.io 现货 → Hyperliquid (仅USD系) → yfinance."""
    p = parse("BTC-USD")
    provider = resolve(p.market)
    route = provider.quote_sources(p)
    assert route[0] is crypto_mod._binance_quote
    assert route[1] is crypto_mod._gate_quote
    assert route[2] is crypto_mod._hl_quote
    assert route[3] is crypto_mod._yf_quote


def test_binance_quote_from_ticker(monkeypatch):
    """Binance ticker: lastPrice/prevClosePrice/priceChangePercent → Quote."""
    fake = {
        "lastPrice": "61000.5",
        "prevClosePrice": "60000.0",
        "priceChangePercent": "1.6674",
    }
    monkeypatch.setattr(crypto_mod, "_binance_spot_raw", lambda pair: fake)

    q = crypto_mod._binance_quote(parse("BTC-USD"))
    assert q.symbol == "BTC-USD"
    assert q.price == 61000.5
    assert q.prev_close == 60000.0
    assert q.currency == "USD"
    assert q.change_pct == pytest.approx(1.6674)


def test_binance_quote_missing_price_raises(monkeypatch):
    """Binance 无有效价格时抛错, 供降级到 yfinance."""
    monkeypatch.setattr(
        crypto_mod, "_binance_spot_raw", lambda pair: {"lastPrice": "0"}
    )
    with pytest.raises(RuntimeError, match="无有效最新价"):
        crypto_mod._binance_quote(parse("BTC-USD"))


def test_binance_pair_mapping():
    """Binance 交易对映射: USD→USDT, 原币计价保留."""
    assert crypto_mod.binance_pair(parse("BTC-USD")) == "BTCUSDT"
    assert crypto_mod.binance_pair(parse("BTC-USDT")) == "BTCUSDT"
    assert crypto_mod.binance_pair(parse("ETH-BTC")) == "ETHBTC"


def test_lst_proxy_quote_uses_sol_base():
    """sSOL 等流动性质押代币无独立行情时按 SOL 代理取价."""
    p = parse("SSOL-USD")
    assert crypto_mod._price_base(p) == "SOL"
    assert crypto_mod.binance_pair(p) == "SOLUSDT"
    assert crypto_mod.gate_pair(p) == "SOL_USDT"
    assert crypto_mod._yahoo_crypto_symbol(p) == "SOL-USD"
    assert crypto_mod._hl_coin(p) == "SOL"


def test_binance_spot_batch_single_request(monkeypatch):
    """多个币对一次 ticker/24hr 请求预热缓存, 后续逐代码不再发网络."""
    rows = [
        {
            "symbol": "BTCUSDT",
            "lastPrice": "61000",
            "prevClosePrice": "60000",
            "priceChangePercent": "1.667",
        },
        {
            "symbol": "ETHUSDT",
            "lastPrice": "3000",
            "prevClosePrice": "2900",
            "priceChangePercent": "3.448",
        },
    ]
    calls: list[tuple[str, dict]] = []

    def fake_get(path, params=None):
        calls.append((path, params or {}))
        return rows

    monkeypatch.setattr(crypto_mod, "_get", fake_get)
    monkeypatch.setattr(crypto_mod, "_spot_cache", {})
    crypto_mod._binance_spot_batch([parse("BTC-USD"), parse("ETH-USDT")])
    assert len(calls) == 1
    assert calls[0][0] == "/api/v3/ticker/24hr"
    assert "BTCUSDT" in calls[0][1]["symbols"]
    assert set(crypto_mod._spot_cache) == {"BTCUSDT", "ETHUSDT"}

    monkeypatch.setattr(
        crypto_mod, "_get", lambda *a, **k: pytest.fail("批量命中后不应再请求")
    )
    assert crypto_mod._binance_quote(parse("BTC-USD")).price == 61000.0
    assert crypto_mod._binance_quote(parse("ETH-USDT")).price == 3000.0


def test_yf_crypto_quote_delegates_to_yahoo_v7(monkeypatch):
    """crypto 的 yfinance 兜底复用股票 v7 报价 (不再走 fast_info)."""
    sentinel = Quote(
        symbol="BTC-USD",
        name="Bitcoin USD",
        price=61000.0,
        prev_close=60000.0,
        change_pct=1.667,
        currency="USD",
        source="yfinance",
    )
    monkeypatch.setattr(crypto_mod, "_yahoo_quote", lambda p: sentinel)
    assert crypto_mod._yf_quote(parse("BTC-USD")) is sentinel


def test_yf_crypto_quote_maps_stablecoin_pair_to_usd(monkeypatch):
    """BTC-USDT 在 Yahoo 不存在: 查询转 BTC-USD, 对外保留原代码/USD."""
    seen: list[str] = []

    def fake_quote(p):
        seen.append(p.yahoo)
        return Quote(
            symbol=p.yahoo,
            name="Bitcoin USD",
            price=61000.0,
            prev_close=60000.0,
            change_pct=1.667,
            currency="USD",
            source="yfinance",
        )

    monkeypatch.setattr(crypto_mod, "_yahoo_quote", fake_quote)
    q = crypto_mod._yf_quote(parse("BTC-USDT"))
    assert seen == ["BTC-USD"]
    assert q.symbol == "BTC-USDT"
    assert q.currency == "USD"


def test_v7_quote_stablecoin_reported_currency_normalized():
    """v7 对 BTC-USDT 自报 currency=USDT: 仍按 symbols 的 USD 等价口径归一."""
    from tracker.providers.stock_yahoo import _quote_from_v7

    q = _quote_from_v7(
        parse("BTC-USDT"),
        {
            "regularMarketPrice": 61000.0,
            "regularMarketPreviousClose": 60000.0,
            "currency": "USDT",
        },
    )
    assert q is not None
    assert q.symbol == "BTC-USDT"  # 代码形态保留 (数据源交易对)
    assert q.currency == "USD"  # 估值口径归一


@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf")])
def test_v7_quote_non_positive_price_returns_none(bad):
    """0/负/NaN/inf 都不能当有效行情, 交给源链/负缓存."""
    from tracker.providers.stock_yahoo import _quote_from_v7

    assert (
        _quote_from_v7(
            parse("BTC-USD"),
            {"regularMarketPrice": bad, "currency": "USD"},
        )
        is None
    )


def test_binance_history_shape(monkeypatch):
    """Binance klines → 标准列名升序 DataFrame."""
    klines = [
        [1788912000000, "78455.8", "79760.0", "77770.0", "78306.43", "14129.92"],
        [1788998400000, "78306.43", "78564.39", "76464.0", "76568.72", "15320.37"],
    ]
    monkeypatch.setattr(crypto_mod, "_get", lambda path, params=None: klines)

    df = crypto_mod._binance_history(parse("BTC-USD"), "2026-09-05", "2026-09-07")
    assert list(df.columns) == ["date", "open", "high", "low", "close", "volume"]
    assert len(df) == 2
    assert df["close"].iloc[0] == 78306.43


def _fake_hl_ctx(coin="BTC", mark="61000.5", prev="60000.0"):
    """构造 HL metaAndAssetCtxs 假响应: [{"universe": [...]}, [ctx, ...]]."""
    universe = {"universe": [{"name": coin}, {"name": "ETH"}]}
    ctxs = [
        {"markPx": mark, "prevDayPx": prev},
        {"markPx": "2400.0", "prevDayPx": "2350.0"},
    ]
    return [universe, ctxs]


def test_hl_quote_from_asset_ctxs(monkeypatch):
    """HL 永续行情: markPx 现价 + prevDayPx 昨收 → Quote (单请求)."""
    monkeypatch.setattr(crypto_mod, "_hl_post", lambda payload: _fake_hl_ctx())

    q = crypto_mod._hl_quote(parse("BTC-USD"))
    assert q.symbol == "BTC-USD"
    assert q.price == 61000.5
    assert q.prev_close == 60000.0
    assert q.change_pct == pytest.approx((61000.5 / 60000.0 - 1) * 100)
    assert q.currency == "USD"


def test_hl_quote_unknown_coin_raises(monkeypatch):
    """HL 永续无此币种时抛错, 供降级到 yfinance."""
    monkeypatch.setattr(crypto_mod, "_hl_post", lambda payload: _fake_hl_ctx())

    with pytest.raises(RuntimeError, match="无此币种"):
        crypto_mod._hl_quote(parse("FOO-USD"))


def test_hl_quote_non_usd_quote_skips(monkeypatch):
    """非USD系计价 (如 ETH-BTC) 直接拒绝, 不发请求."""
    called = []
    monkeypatch.setattr(crypto_mod, "_hl_post", lambda payload: called.append(payload))

    with pytest.raises(ValueError, match="计价货币 BTC 非 USD 系"):
        crypto_mod._hl_quote(parse("ETH-BTC"))
    assert called == []


def test_hl_history_shape(monkeypatch):
    """HL candleSnapshot → 标准列名升序 DataFrame."""
    bars = [
        {
            "t": 1788912000000,
            "o": "78455.8",
            "h": "79760.0",
            "l": "77770.0",
            "c": "78306.43",
            "v": "14129.92",
        },
        {
            "t": 1788998400000,
            "o": "78306.43",
            "h": "78564.39",
            "l": "76464.0",
            "c": "76568.72",
            "v": "15320.37",
        },
    ]
    monkeypatch.setattr(crypto_mod, "_hl_post", lambda payload: bars)

    df = crypto_mod._hl_history(parse("BTC-USD"), "2026-09-05", "2026-09-07")
    assert list(df.columns) == ["date", "open", "high", "low", "close", "volume"]
    assert len(df) == 2
    assert df["close"].iloc[0] == 78306.43
    assert df["date"].iloc[0] < df["date"].iloc[1]


def test_crypto_quote_falls_back_to_hyperliquid(monkeypatch):
    """Binance 失败 → HL 接管; 记录的 errors 为空."""

    def failing_binance(p):
        raise RuntimeError("Binance API 不可达")

    monkeypatch.setattr(crypto_mod, "_binance_quote", failing_binance)
    monkeypatch.setattr(crypto_mod, "_hl_quote", lambda p: _q(p.yahoo, 61000.5))

    quotes, errors, notes = get_quotes(["BTC-USD"])
    assert quotes["BTC-USD"].price == 61000.5
    assert errors == {}


def test_crypto_yf_history_fallback_uses_shared_yahoo_adapter(monkeypatch):
    """yfinance 历史降级: crypto 对走统一 Yahoo 日线适配 (无 OpenBB 依赖)."""

    def fake_history(symbol, start_date, end_date=None, **kwargs):
        assert symbol == "BTC-USD"
        return pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01", "2026-01-02"]),
                "open": [1.0, 2.0],
                "high": [1.0, 2.0],
                "low": [1.0, 2.0],
                "close": [1.0, 2.0],
                "volume": [10.0, 20.0],
            }
        )

    monkeypatch.setattr(crypto_mod, "yahoo_history", fake_history)
    df = crypto_mod._yf_history(parse("BTC-USD"), "2026-01-01", None)
    assert list(df.columns) == ["date", "open", "high", "low", "close", "volume"]
    assert len(df) == 2


class TestProviderDomainIsolation:
    def test_batch_yahoo_failure_does_not_kill_other_domains(self, monkeypatch):
        """Yahoo 批量源故障时返回空表 (逐代码源链兜底), 不向上抛连坐 cn/crypto 域."""
        from tracker.providers import stock_yahoo

        def _boom(*a, **k):
            raise RuntimeError("Yahoo quote unavailable")

        monkeypatch.setattr(stock_yahoo, "_yahoo_quote_json", _boom)
        out = stock_yahoo._yahoo_batch([parse("AAPL")])
        assert out == {}

    def test_akshare_history_empty_raises_readable(self, monkeypatch):
        """akshare 无数据返回无列空表: 可读 RuntimeError, 不是裸 KeyError 'date'."""
        from tracker.providers import stock_akshare

        class FakeAk:
            def stock_zh_a_hist(self, **kw):
                return pd.DataFrame()

        monkeypatch.setattr(stock_akshare, "_ak", lambda: FakeAk())
        with pytest.raises(RuntimeError, match="无历史数据"):
            stock_akshare._akshare_history(parse("600519.SS"), "2026-01-01")


def _patch_yahoo_history(monkeypatch, df: pd.DataFrame):
    """把 stock_yahoo 的历史适配换成固定 DataFrame (测便士折算, 不碰网络)."""
    from tracker.providers import stock_yahoo as gs

    monkeypatch.setattr(gs, "yahoo_history", lambda *a, **k: df.copy())


def _lse_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.to_datetime(["2026-10-23", "2026-10-24"]),
            "open": [108.0, 109.0],
            "high": [109.0, 110.0],
            "low": [107.0, 108.0],
            "close": [109.01, 109.5],
            "volume": [1.0, 1.0],
        }
    )


def test_lse_gbp_quoted_history_not_divided(monkeypatch):
    """Yahoo 报 GBP 的是真英镑报价 (VUSA.L), 历史价不能再 ÷100."""
    from tracker.providers import stock_yahoo as gs

    _patch_yahoo_history(monkeypatch, _lse_df())
    monkeypatch.setattr(gs, "_yahoo_quote_currency", lambda y: "GBP")
    out = gs._yahoo_history(parse("VUSA.L"), "2026-01-01")
    assert out["close"].iloc[-1] == pytest.approx(109.5)


def test_lse_gbp_pence_history_still_divided(monkeypatch):
    """Yahoo 报 GBp 的仍是便士报价 (VOD.L), 历史价 ÷100 折成英镑."""
    from tracker.providers import stock_yahoo as gs

    _patch_yahoo_history(monkeypatch, _lse_df())
    monkeypatch.setattr(gs, "_yahoo_quote_currency", lambda y: "GBp")
    out = gs._yahoo_history(parse("VOD.L"), "2026-01-01")
    assert out["close"].iloc[-1] == pytest.approx(1.095)


def test_prefer_akshare_skips_yahoo_batch_for_hk(monkeypatch):
    from tracker.providers import orchestration as orch
    from tracker.providers.base import Quote

    batch_syms: list[str] = []
    fetched: list[tuple[str, bool]] = []

    def fake_batch(plist):
        batch_syms.extend(p.yahoo for p in plist)
        return {}

    def fake_fetch(domain, plist, prefer, errors, crypto_source="auto"):
        fetched.extend((p.yahoo, prefer) for p in plist)
        return {
            p.yahoo: Quote(
                symbol=p.yahoo,
                name=p.yahoo,
                price=1.0,
                prev_close=1.0,
                change_pct=0.0,
                currency="HKD",
            )
            for p in plist
        }

    monkeypatch.setattr(orch, "_yahoo_batch", fake_batch)
    monkeypatch.setattr(orch, "_fetch_domain", fake_fetch)
    orch.get_quotes(["0700.HK", "AAPL"], prefer_akshare=True)
    assert "0700.HK" not in batch_syms
    assert "AAPL" in batch_syms
    assert ("0700.HK", True) in fetched


def test_gate_history_continues_after_short_first_window(monkeypatch):
    listing = int(pd.Timestamp("2023-05-01", tz="UTC").timestamp())
    calls = {"n": 0}

    def fake_gate_get(path, params):
        calls["n"] += 1
        frm, to = int(params["from"]), int(params["to"])
        ts = max(frm, listing)
        ts -= ts % 86_400
        rows = []
        while ts <= to and len(rows) < 1000:
            rows.append([str(ts), "0", "1.0", "1.1", "0.9", "1.0", "100", "1"])
            ts += 86_400
        return rows

    monkeypatch.setattr(crypto_mod, "_gate_get", fake_gate_get)
    df = crypto_mod._gate_history(parse("SUI-USD"), "2021-09-23", "2026-10-27")
    assert calls["n"] > 1, "首窗不满 1000 根时不能直接结束"
    assert df["date"].max() >= pd.Timestamp("2026-10-20")
    assert len(df) > 1000


class TestCryptoFixes:
    def test_gate_history_paginates_within_point_limit(self, monkeypatch):
        """单请求窗口截到 1000 点以内: 长区间翻页拼全 (修复前全区间 400)."""
        spans = []

        def fake_get(path, params):
            spans.append((params["to"] - params["from"]) / 86400 + 1)
            if spans[-1] > 1000:
                raise RuntimeError("Gate.io 400: range too broad")
            ts = params["from"]
            return [
                [ts + i * 86400, 100, 50, 51, 49, 50, 10, True]
                for i in range(int(spans[-1]))
            ]

        monkeypatch.setattr(crypto_mod, "_gate_get", fake_get)
        df = crypto_mod._gate_history(parse("BTC-USD"), "2023-01-01", "2025-12-15")
        assert len(spans) >= 2
        assert all(s <= 1000 for s in spans)
        assert len(df) == (pd.Timestamp("2025-12-15") - pd.Timestamp("2023-01-01")).days + 1

    def test_bad_spot_response_not_cached(self, monkeypatch):
        """lastPrice<=0 的坏响应不写缓存 (不会把错误连播 5 秒)."""
        crypto_mod._spot_cache.clear()
        monkeypatch.setattr(crypto_mod, "_get", lambda path, params: {"lastPrice": "0"})
        # 坏响应照常返回 (由 _binance_quote 抛错降级), 但不占缓存
        assert crypto_mod._binance_spot_raw("BADUSDT") == {"lastPrice": "0"}
        assert "BADUSDT" not in crypto_mod._spot_cache
        monkeypatch.setattr(crypto_mod, "_get", lambda path, params: {"lastPrice": "5"})
        assert crypto_mod._binance_spot_raw("GOODUSDT") == {"lastPrice": "5"}
        assert "GOODUSDT" in crypto_mod._spot_cache

    def test_source_index_derived_from_prefers(self):
        from tracker.providers.crypto import (
            CRYPTO_SOURCE_PREFERS,
            _CRYPTO_SOURCE_INDEX,
        )

        expected = {
            s: i for i, s in enumerate(s for s in CRYPTO_SOURCE_PREFERS if s != "auto")
        }
        for k, v in expected.items():
            assert _CRYPTO_SOURCE_INDEX[k] == v
        assert _CRYPTO_SOURCE_INDEX["gate.io"] == _CRYPTO_SOURCE_INDEX["gate"]


def test_yf_crypto_history_maps_stablecoin_pair_to_usd(monkeypatch):
    """BTC-USDT 历史降级同样转 BTC-USD (Yahoo 没有 BTC-USDT 交易对)."""
    seen: list[str] = []

    def fake_history(symbol, start_date, end_date=None, **kwargs):
        seen.append(symbol)
        return pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01"]),
                "open": [1.0],
                "high": [1.0],
                "low": [1.0],
                "close": [1.0],
                "volume": [1.0],
            }
        )

    monkeypatch.setattr(crypto_mod, "yahoo_history", fake_history)
    df = crypto_mod._yf_history(parse("BTC-USDT"), "2026-01-01", None)
    assert len(df) == 1 and seen == ["BTC-USD"]
