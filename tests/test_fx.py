import pandas as pd
import pytest

import tracker.fx as fx


def no_cfets(monkeypatch):
    monkeypatch.setattr(fx, "_cfets_rate", lambda s, d: None)


#: 方向感知的 CFETS mock: 1 外币兑 CNY (USD=7.1, CNY=1.0)
_TABLE = {"USD": 7.1, "CNY": 1.0}


def cfets(monkeypatch):
    monkeypatch.setattr(
        fx, "_cfets_rate", lambda s, d: _TABLE[s] / _TABLE[d] if s in _TABLE and d in _TABLE else None
    )


def test_get_rate_identity():
    assert fx.get_rate("USD", "USD") == 1.0


def test_get_rate_rejects_placeholder_currency(monkeypatch):
    """'-'/'NONE' 等占位币种不能进入伪货币对查询 (会取回 USD/CNY 汇率)."""
    called: list[tuple[str, str]] = []
    monkeypatch.setattr(fx, "_cfets_rate", lambda s, d: 1.0)
    monkeypatch.setattr(
        fx, "_pair_rate", lambda a, b: called.append((a, b)) or 6.67
    )
    for bad in ("-", "", "NONE", "N/A"):
        assert fx.get_rate(bad, "CNY") is None
        assert fx.get_rate("CNY", bad) is None
    assert fx.get_rate("-", "-") is None
    assert called == []


def test_fx_history_rejects_placeholder_currency(monkeypatch):
    """历史汇率同样不能把占位币种拼成 '-CNY=X' 伪货币对."""
    called: list[str] = []
    monkeypatch.setattr(
        fx, "_yahoo_pair_history", lambda pair, *a, **k: called.append(pair)
    )
    assert fx.get_fx_history("-", "CNY", "2026-01-01", "2026-02-01") is None
    assert fx.get_fx_history("CNY", "N/A", "2026-01-01", "2026-02-01") is None
    assert called == []


def test_get_fx_rates_reports_placeholder_as_missing(monkeypatch):
    monkeypatch.setattr(fx, "_cfets_rate", lambda s, d: None)
    monkeypatch.setattr(fx, "_pair_rate", lambda a, b: 6.67)
    rates, missing = fx.get_fx_rates("CNY", ["-", "NONE"])
    assert rates == {}
    assert missing == ["-", "NONE"]


def test_cfets_nan_rejected(monkeypatch):
    monkeypatch.setattr(fx, "_cfets_rate", lambda s, d: float("nan"))
    monkeypatch.setattr(fx, "_pair_rate", lambda a, b: 7.5)
    assert fx.get_rate("USD", "CNY") == 7.5


def test_cfets_table_skips_nan(monkeypatch):
    monkeypatch.setattr(fx, "_cfets_cache", (0.0, {}))
    monkeypatch.setattr(fx, "_cfets_fail_until", 0.0)
    df = pd.DataFrame(
        {
            "货币对": ["USD/CNY", "EUR/CNY", "HKD/CNY"],
            "买报价": [6.70, float("nan"), 0.855],
            "卖报价": [6.72, 7.79, 0.856],
        }
    )

    class FakeAk:
        def fx_spot_quote(self, **kw):
            return df

    import sys

    monkeypatch.setitem(sys.modules, "akshare", FakeAk())
    table = fx._cfets_table()
    assert abs(table["USD"] - 6.71) < 1e-9
    assert abs(table["HKD"] - 0.8555) < 1e-9
    assert "EUR" not in table


def test_cfets_table_skips_zero_mid(monkeypatch):
    """中价为 0 的货币对不入表, 否则交叉汇率会除零崩溃."""
    monkeypatch.setattr(fx, "_cfets_cache", (0.0, {}))
    df = pd.DataFrame(
        {
            "货币对": ["USD/CNY", "EUR/CNY"],
            "买报价": [6.70, 0.0],
            "卖报价": [6.72, 0.0],
        }
    )

    class FakeAk:
        def fx_spot_quote(self, **kw):
            return df

    import sys

    monkeypatch.setitem(sys.modules, "akshare", FakeAk())
    table = fx._cfets_table()
    assert abs(table["USD"] - 6.71) < 1e-9
    assert "EUR" not in table


def test_cfets_zero_rate_degrades_to_yahoo(monkeypatch):
    """CFETS 表里出现 0 汇率时降级到 yahoo 兜底, 不抛 ZeroDivisionError."""
    monkeypatch.setattr(
        fx, "_cfets_table", lambda: {"CNY": 1.0, "USD": 6.71, "EUR": 0.0}
    )
    monkeypatch.setattr(fx, "_pair_rate", lambda a, b: 7.5)
    assert fx.get_rate("USD", "EUR") == 7.5


def test_cfets_failure_is_short_cached(monkeypatch):
    """CFETS 失败后短暂冷却: 同一轮多币种/多次 rerun 不能反复等 8s 超时."""
    import sys

    monkeypatch.setattr(fx, "_cfets_cache", (0.0, {}))
    monkeypatch.setattr(fx, "_cfets_fail_until", 0.0)
    calls = {"n": 0}

    class FakeAk:
        def fx_spot_quote(self, **kw):
            calls["n"] += 1
            raise RuntimeError("cfets down")

    monkeypatch.setitem(sys.modules, "akshare", FakeAk())
    assert fx._cfets_table() == {"CNY": 1.0}
    assert fx._cfets_table() == {"CNY": 1.0}
    assert calls["n"] == 1


def test_cfets_first(monkeypatch):
    monkeypatch.setattr(fx, "_cfets_rate", lambda s, d: 7.1)
    monkeypatch.setattr(fx, "_yahoo_pair", lambda p: 7.2)
    assert fx.get_rate("USD", "CNY") == 7.1


def test_yahoo_direct_pair(monkeypatch):
    no_cfets(monkeypatch)
    monkeypatch.setattr(fx, "_yahoo_pair", lambda p: 7.2 if p == "USDCNY=X" else None)
    assert fx.get_rate("USD", "CNY") == 7.2


def test_yahoo_inverse_pair(monkeypatch):
    no_cfets(monkeypatch)
    monkeypatch.setattr(fx, "_yahoo_pair", lambda p: 0.14 if p == "CNYUSD=X" else None)
    assert abs(fx.get_rate("USD", "CNY") - 1 / 0.14) < 1e-9


def test_yahoo_usd_bridge(monkeypatch):
    no_cfets(monkeypatch)

    def fake(pair):
        return {"HKDUSD=X": 0.128, "USDCNY=X": 7.1}.get(pair)

    monkeypatch.setattr(fx, "_yahoo_pair", fake)
    assert abs(fx.get_rate("HKD", "CNY") - 0.128 * 7.1) < 1e-9


def test_all_fail_returns_none(monkeypatch):
    no_cfets(monkeypatch)
    monkeypatch.setattr(fx, "_yahoo_pair", lambda p: None)
    assert fx.get_rate("HKD", "CNY") is None


def test_cfets_table_parsing(monkeypatch):
    monkeypatch.setattr(fx, "_cfets_cache", (0.0, {}))
    df = pd.DataFrame(
        {
            "货币对": ["USD/CNY", "100JPY/CNY", "EUR/USD"],
            "买报价": [6.70, 4.30, 1.16],
            "卖报价": [6.72, 4.32, 1.17],
        }
    )

    class FakeAk:
        def fx_spot_quote(self, **kw):
            return df

    import sys

    monkeypatch.setitem(sys.modules, "akshare", FakeAk())
    table = fx._cfets_table()
    assert table["CNY"] == 1.0
    assert abs(table["USD"] - 6.71) < 1e-9
    assert abs(table["JPY"] - 0.0431) < 1e-9
    assert "EUR" not in table


def test_cfets_cross_rate(monkeypatch):
    monkeypatch.setattr(fx, "_cfets_cache", (0.0, {}))
    monkeypatch.setattr(
        fx, "_cfets_table", lambda: {"CNY": 1.0, "USD": 6.71, "HKD": 0.855}
    )
    assert abs(fx.get_rate("HKD", "USD") - 0.855 / 6.71) < 1e-9
    assert abs(fx.get_rate("USD", "HKD") - 6.71 / 0.855) < 1e-9


def test_get_fx_rates(monkeypatch):
    no_cfets(monkeypatch)
    monkeypatch.setattr(fx, "_yahoo_pair", lambda p: 7.2 if p == "USDCNY=X" else None)
    rates, missing = fx.get_fx_rates("CNY", ["USD", "CNY", "ZZZ"])
    assert rates == {"USD": 7.2, "CNY": 1.0}
    assert missing == ["ZZZ"]


def _fx_frame(values, start="2025-01-01"):
    return pd.DataFrame(
        {
            "date": pd.date_range(start, periods=len(values), freq="D"),
            "close": values,
        }
    )


def test_fx_history_direct_pair(monkeypatch):
    monkeypatch.setattr(fx, "_fx_hist_cache", {})
    calls = []

    def fake(pair, start, end=None):
        calls.append(pair)
        return _fx_frame([0.9, 0.91]) if pair == "HKDCNY=X" else None

    monkeypatch.setattr(fx, "_yahoo_pair_history", fake)
    df = fx.get_fx_history("hkd", "cny", "2025-01-01", "2025-01-05")
    assert calls == ["HKDCNY=X"]
    assert list(df["close"]) == [0.9, 0.91]


def test_fx_history_inverse_pair(monkeypatch):
    monkeypatch.setattr(fx, "_fx_hist_cache", {})
    monkeypatch.setattr(
        fx,
        "_yahoo_pair_history",
        lambda pair, start, end=None: (
            _fx_frame([2.0]) if pair == "CNYHKD=X" else None
        ),
    )
    df = fx.get_fx_history("HKD", "CNY", "2025-01-01")
    assert df["close"].iloc[0] == 0.5


def test_fx_history_identity_and_cache(monkeypatch):
    monkeypatch.setattr(fx, "_fx_hist_cache", {})
    df = fx.get_fx_history("CNY", "CNY", "2025-01-01")
    assert list(df["close"]) == [1.0]

    calls = []

    def fake(pair, start, end=None):
        calls.append(pair)
        return _fx_frame([0.9])

    monkeypatch.setattr(fx, "_yahoo_pair_history", fake)
    first = fx.get_fx_history("HKD", "CNY", "2025-01-01", "2025-01-05")
    second = fx.get_fx_history("HKD", "CNY", "2025-01-01", "2025-01-05")
    assert calls == ["HKDCNY=X"]  # 第二次命中进程内缓存
    assert list(first["close"]) == list(second["close"]) == [0.9]


def test_fx_history_failure_returns_none(monkeypatch):
    monkeypatch.setattr(fx, "_fx_hist_cache", {})
    monkeypatch.setattr(fx, "_yahoo_pair_history", lambda *a, **kw: None)
    assert fx.get_fx_history("HKD", "CNY", "2025-01-01") is None


# ---------- 稳定币计价按 USD 等价估值 ----------


def test_stablecoin_quote_equals_usd(monkeypatch):
    """USDT/USDC/FDUSD… 计价与 USD 同口径: 汇率链没有稳定币→X 通道,
    不归一会让持仓整行拿不到汇率被排除出视图。"""
    cfets(monkeypatch)
    assert fx.get_rate("USDT", "CNY") == fx.get_rate("USD", "CNY") == 7.1
    assert fx.get_rate("CNY", "USDC") == fx.get_rate("CNY", "USD")
    # 自反: 稳定币 ↔ USD 恒为 1
    assert fx.get_rate("USDT", "USD") == 1.0
    assert fx.get_rate("FDUSD", "USDC") == 1.0


def test_stablecoin_base_currency_resolves(monkeypatch):
    """base_currency 是稳定币 (钱包导入 --base-currency USDT) 时也能取到汇率."""
    cfets(monkeypatch)
    rates, missing = fx.get_fx_rates("USDT", ["USD", "CNY"])
    assert missing == []
    assert rates["USD"] == 1.0
    assert abs(rates["CNY"] - 1 / 7.1) < 1e-12


def test_stablecoin_fx_history_substituted(monkeypatch):
    """历史汇率 (比例线汇率调整) 同样按 USD 等价折算, 缓存键也归一."""
    monkeypatch.setattr(fx, "_fx_hist_cache", {})
    seen = []

    def fake(pair, start, end=None):
        seen.append(pair)
        return _fx_frame([7.1])

    monkeypatch.setattr(fx, "_yahoo_pair_history", fake)
    df = fx.get_fx_history("USDT", "CNY", "2025-01-01")
    assert df is not None and df["close"].iloc[0] == 7.1
    assert seen == ["USDCNY=X"]  # 请求的就是 USD 直盘


def test_cfets_parses_cny_base_reverse_quotes(monkeypatch):
    """CFETS 的 CNY/KRW、CNY/MYR 反向报价行也要入表 (此前整行被忽略)."""
    monkeypatch.setattr(fx, "_cfets_cache", (0.0, {}))
    monkeypatch.setattr(fx, "_cfets_fail_until", 0.0)
    df = pd.DataFrame(
        {
            "货币对": ["USD/CNY", "CNY/KRW", "CNY/MYR"],
            "买报价": [6.70, 169.0, 0.60],
            "卖报价": [6.72, 171.0, 0.62],
        }
    )

    class FakeAk:
        def fx_spot_quote(self, **kw):
            return df

    import sys

    monkeypatch.setitem(sys.modules, "akshare", FakeAk())
    table = fx._cfets_table()
    assert table["KRW"] == pytest.approx(1 / 170.0)
    assert table["MYR"] == pytest.approx(1 / 0.61)
    assert fx.get_rate("KRW", "CNY") == pytest.approx(1 / 170.0)


def test_cnh_cny_identity_without_network(monkeypatch):
    """项目把 CNH 近似为 CNY: 两者换算恒等且历史汇率恒 1 (不查行情)."""
    monkeypatch.setattr(
        fx,
        "_yahoo_pair_history",
        lambda *a, **k: pytest.fail("CNH/CNY 不应发网络请求"),
    )
    assert fx.get_rate("CNH", "CNY") == 1.0
    df = fx.get_fx_history("CNH", "CNY", "2025-01-01")
    assert df is not None and list(df["close"]) == [1.0]


def test_stablecoin_base_fx_cache_canonicalized(monkeypatch):
    """base=USDT 写入的汇率缓存按 USD 落库, 数据健康按规范化币种读取可命中."""
    from tracker import cache as cache_mod

    cache_mod.clear_fx()
    monkeypatch.setattr(
        fx,
        "_cfets_rate",
        lambda s, d: 0.14 if (s, d) == ("CNY", "USD") else None,
    )
    rates, missing = fx.get_fx_rates("USDT", ["CNY"])
    assert missing == []
    assert rates["CNY"] == pytest.approx(0.14)
    cached, _ = cache_mod.get_fx_cached("USD", ["CNY"])
    assert cached["CNY"] == pytest.approx(0.14)
    # 等价但不同字符串的请求返回恒等 1, 不依赖磁盘行
    ident, _ = cache_mod.get_fx_cached("USDT", ["USD"])
    assert ident["USD"] == 1.0
