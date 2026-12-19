"""指数域 (IX.<KEY>) 测试: 代码解析/路由隔离/provider 源链/K线门面 (不联网)."""

from __future__ import annotations

import pandas as pd
import pytest

from tracker import prices
from tracker.providers import PROVIDERS, provider_for
from tracker.providers.base import resolve
from tracker.providers.index import IndexProvider
from tracker.symbols import INDEX_CATALOG, Market, index_label, parse, type_for_symbol


# ---------- 代码解析 ----------


def test_index_symbols_parse_to_index_domain():
    p = parse("IX.DXY")
    assert p.yahoo == "IX.DXY"
    assert p.market is Market.INDEX
    assert p.type == "index"
    assert p.currency == "USD"


def test_index_parse_case_insensitive():
    assert parse("ix.vix").yahoo == "IX.VIX"
    assert parse(" Ix.Csi300 ").yahoo == "IX.CSI300"


def test_index_cn_entries_expose_akshare_code():
    assert (
        parse("IX.CSI300").ak_code == "000300"
        or INDEX_CATALOG["CSI300"]["ak"] == "sh000300"
    )


def test_unknown_index_key_rejected():
    with pytest.raises(ValueError, match="未收录的指数代码"):
        parse("IX.NOPE")


def test_type_for_symbol_routes_index_exclusively():
    assert type_for_symbol("IX.NDX") == "index"
    # 指数与股票/加密货币互不误判
    assert type_for_symbol("AAPL") == "global"
    assert type_for_symbol("600519.SS") == "cn"
    assert type_for_symbol("BTC-USD") == "crypto"


def test_index_symbols_never_leak_into_stock_domains():
    for key in INDEX_CATALOG:
        assert parse(f"IX.{key}").type == "index"
        assert parse(f"IX.{key}").market is Market.INDEX


# ---------- provider 路由 ----------


def test_resolve_routes_index_domain():
    assert resolve("index").name == "index"
    assert isinstance(resolve("index"), IndexProvider)
    assert isinstance(provider_for(Market.INDEX), IndexProvider)
    assert PROVIDERS["index"] is resolve("index")


def test_index_provider_source_chains():
    provider = IndexProvider()
    # 中国指数: akshare 优先 (与 A 股域数据源惯例一致)
    cn = parse("IX.SSE")
    chains = provider.history_sources(cn, "2025-01-01", None)
    assert chains[0].__name__ == "ak"  # akshare 新浪源优先
    assert chains[1].__name__ == "yf"
    # 目录中无 ak 代码且不在美股新浪表的指数: 仅 yfinance
    vix = parse("IX.VIX")
    assert len(provider.history_sources(vix, "2025-01-01", None)) == 1


def test_ccement_catalog_entries_parse_to_index_domain():
    """水泥网 8 指数: 目录合法 + 统一带 ccement 路由字段 (无 ak/yf 源)."""
    ccement_keys = [k for k, e in INDEX_CATALOG.items() if "ccement" in e]
    assert len(ccement_keys) == 8
    for key in ccement_keys:
        p = parse(f"IX.{key}")
        assert p.type == "index"
        assert p.market is Market.INDEX
        e = INDEX_CATALOG[key]
        assert "ak" not in e and "yf" not in e


def test_ccement_source_chain_is_exclusive():
    """水泥网指数源链只有专属 cc 源, 不落入 yfinance/akshare 误查."""
    provider = IndexProvider()
    chains = provider.history_sources(parse("IX.CEMPI"), "2025-01-01", None)
    assert [f.__name__ for f in chains] == ["cc"]


# ---------- 商品期货源 (碳酸锂主力连续) ----------


def test_futures_catalog_entries_parse_to_index_domain():
    """商品期货指数: 目录合法 + 统一带 futures 路由字段 (无 ak/yf/ccement 源)."""
    futures_keys = [k for k, e in INDEX_CATALOG.items() if "futures" in e]
    assert futures_keys == ["AU", "AG", "JD", "M", "A", "B", "LH", "LC"]
    for key in futures_keys:
        p = parse(f"IX.{key}")
        assert p.type == "index"
        assert p.market is Market.INDEX
        e = INDEX_CATALOG[key]
        assert "ak" not in e and "yf" not in e and "ccement" not in e


def test_futures_entries_use_matching_sina_main_continuous():
    """futures 代码必须是同名品种的新浪主连 (<KEY>0), 代码错位会静默画出别的品种."""
    for key, e in INDEX_CATALOG.items():
        if "futures" not in e:
            continue
        assert e["futures"] == f"{key}0", f"IX.{key} 的主连代码应为 {key}0"
        assert e.get("currency"), f"IX.{key} 缺少报价单位"


def test_futures_source_chain_is_exclusive():
    """商品期货源链只有专属 ft 源 (主力连续无第二数据源)."""
    provider = IndexProvider()
    chains = provider.history_sources(parse("IX.LC"), "2025-01-01", None)
    assert [f.__name__ for f in chains] == ["ft"]


def test_us_index_sina_fallback_uses_matching_index(monkeypatch):
    """美股指数的新浪兜底代码必须与目录同名指数一致.

    NDX = 纳斯达克 100, 新浪代码是 .NDX; .IXIC 是纳斯达克综合指数 (成分与
    点位都不同)。映射错会在 yfinance 失败时静默展示另一条指数。
    """
    from tracker.providers import index as idx_mod

    assert idx_mod._AK_US_SINA == {
        "SPX": ".INX",
        "NDX": ".NDX",
        "DJI": ".DJI",
    }

    calls: list[str] = []

    class FakeAk:
        @staticmethod
        def index_us_stock_sina(symbol):
            calls.append(symbol)
            return pd.DataFrame(
                {
                    "date": pd.to_datetime(["2026-10-14", "2026-10-15"]),
                    "open": [1.0, 1.1],
                    "high": [1.2, 1.3],
                    "low": [0.9, 1.0],
                    "close": [1.1, 1.2],
                    "volume": [0.0, 0.0],
                }
            )

    monkeypatch.setattr(idx_mod, "_ak", lambda: FakeAk)
    df = idx_mod._ak_index_history(parse("IX.NDX"), "2026-10-01", None)
    assert calls == [".NDX"]
    assert list(df.columns) == ["date", "open", "high", "low", "close", "volume"]
    assert len(df) == 2


def test_futures_history_renames_sina_columns(monkeypatch):
    """新浪中文列名 → date/open/high/low/close/volume, 持仓量/动态结算价丢弃."""
    from tracker.providers import index as idx_mod

    class FakeAk:
        @staticmethod
        def futures_main_sina(symbol):
            assert symbol == "LC0"
            return pd.DataFrame(
                {
                    "日期": pd.date_range("2026-10-13", periods=3, freq="D"),
                    "开盘价": [104200.0, 106000.0, 99980.0],
                    "最高价": [108260.0, 106700.0, 102480.0],
                    "最低价": [102000.0, 101000.0, 98000.0],
                    "收盘价": [105480.0, 102800.0, 100540.0],
                    "成交量": [314846.0, 339357.0, 307605.0],
                    "持仓量": [422392.0, 427300.0, 418547.0],
                    "动态结算价": [105480.0, 102800.0, 100540.0],
                }
            )

    monkeypatch.setattr(idx_mod, "_ak", lambda: FakeAk)
    df = idx_mod._ak_futures_history(parse("IX.LC"), "2026-10-14", None)
    assert list(df.columns) == ["date", "open", "high", "low", "close", "volume"]
    assert len(df) == 2  # 本地切片: 只保留 >= start_date
    assert df.iloc[-1]["close"] == pytest.approx(100540.0)
    assert df.iloc[-1]["volume"] == pytest.approx(307605.0)


def test_futures_history_rejects_empty_series(monkeypatch):
    """接口返回空数据必须报错, 不能产出空 DataFrame 静默通过."""
    from tracker.providers import index as idx_mod

    class FakeAk:
        @staticmethod
        def futures_main_sina(symbol):
            return pd.DataFrame()

    monkeypatch.setattr(idx_mod, "_ak", lambda: FakeAk)
    with pytest.raises(RuntimeError, match="空数据"):
        idx_mod._ak_futures_history(parse("IX.LC"), "2025-01-01", None)


def test_ccement_points_parses_dynamic_index_all(monkeypatch):
    """getPriceIndex 聚合载荷用 dynamicIndexAll (独立端点用 dynamicIndex), 都要能解析."""
    from tracker.providers import index as idx_mod

    d = {
        "dynamicIndexDate": ["2026-09-22", "2026-09-23"],
        "dynamicIndexAll": [95.77, 95.95],
    }
    df = idx_mod._ccement_points(d)
    assert list(df.columns) == ["date", "close", "open", "high", "low", "volume"]
    assert df.iloc[-1]["close"] == pytest.approx(95.95)
    assert (df["volume"] == 0.0).all()
    # 独立端点键名: dynamicIndex (可能是 JSON 字符串)
    d2 = {"dynamicIndexDate": ["2026-09-23"], "dynamicIndex": "[291.28]"}
    df2 = idx_mod._ccement_points(d2)
    assert df2.iloc[-1]["close"] == pytest.approx(291.28)


def test_ccement_kline_parses_weekly_rows(monkeypatch):
    """cementkline 行结构 → date/open/high/low/close/volume, 涨跌列丢弃."""
    from tracker.providers import index as idx_mod

    rows = [[1789948800000, 95.77, 95.95, 95.77, 95.95, 95.77, 0.18, 0.19]]
    df = idx_mod._ccement_kline(rows)
    assert list(df.columns) == ["date", "open", "high", "low", "close", "volume"]
    assert df.iloc[0]["close"] == pytest.approx(95.95)
    assert df.iloc[0]["date"] == pd.Timestamp("2026-09-21")


def test_ccement_history_rejects_empty_series(monkeypatch):
    """接口返回空序列必须报错, 不能产出空 DataFrame 静默通过."""
    from tracker.providers import index as idx_mod

    monkeypatch.setattr(
        idx_mod,
        "_ccement_post",
        lambda path, data: {"dynamicIndexDate": [], "dynamicIndex": []},
    )
    with pytest.raises(RuntimeError, match="空序列"):
        idx_mod._ccement_history(parse("IX.CSPI"), "2025-01-01", None)


def test_index_provider_rejects_quote():
    with pytest.raises(NotImplementedError):
        IndexProvider().fetch_quote(parse("IX.DXY"), prefer_first=False)


# ---------- 恒生官方 API 源 (港股组 + AH股溢价指数) ----------


# 恒生官网内部指数代码 → 目录 key (代码错位会静默画出别的指数, 与 futures
# 测试同思路锁死映射; 全部为实测可用代码, 见目录港股组注释)
_HSI_CODE_MAP = {
    "HSI": "00001.00",
    "HSCEI": "00014.00",
    "HSTECH": "02083.00",
    "HSCCI": "00015.00",
    "HSCI": "00011.00",
    "HSHK35": "00020.00",
    "HSHKI": "02019.00",
    "VHSI": "01050.00",
    "HSIII": "02016.00",
    "HSHCI": "02017.00",
    "HSCGSI": "02018.00",
    "HSBIO": "02077.00",
    "HSAHP": "01044.00",
}


def test_hsi_catalog_entries_parse_to_index_domain():
    """恒生官网指数: 目录合法 + 统一带 hsi 路由字段 (无 ak/yf/ccement/futures 源)."""
    hsi_keys = [k for k, e in INDEX_CATALOG.items() if "hsi" in e]
    assert hsi_keys == list(_HSI_CODE_MAP)
    for key in hsi_keys:
        p = parse(f"IX.{key}")
        assert p.type == "index"
        assert p.market is Market.INDEX
        e = INDEX_CATALOG[key]
        assert not ({"ak", "yf", "ccement", "futures"} & set(e))
        assert e.get("currency"), f"IX.{key} 缺少币种展示"


def test_hsi_internal_codes_match_catalog():
    """hsi 内部代码与官网目录一一对应 (官网目录接口 data=allIndexes 实测核对)."""
    for key, code in _HSI_CODE_MAP.items():
        assert INDEX_CATALOG[key]["hsi"] == code


def test_hsi_source_chain_is_exclusive():
    """恒生官网指数源链只有专属 hs 源 (官网零鉴权, 全组无第二数据源)."""
    provider = IndexProvider()
    for key in ("HSAHP", "HSI", "HSTECH"):
        chains = provider.history_sources(parse(f"IX.{key}"), "2025-01-01", None)
        assert [f.__name__ for f in chains] == ["hs"]


class _FakeResp:
    def __init__(self, payload, status=200, text="", content=None):
        self._payload = payload
        self.status_code = status
        self.text = text
        if content is not None:
            self.content = content
        else:
            self.content = text.encode("utf-8") if isinstance(text, str) else b""

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


def _fake_hsi_requests(payload, calls, status=200):
    class FakeRequests:
        @staticmethod
        def get(url, params=None, headers=None, timeout=None):
            calls.append({"url": url, "params": params, "headers": headers})
            return _FakeResp(payload, status)

    return FakeRequests


_HSI_PAYLOAD = {
    "code": "0",
    "message": "success",
    "data": [
        {
            "indexCode": "01044.00",
            "indexName": "恒生沪深港通AH股溢价指数",
            "valueHistory": [
                {"date": "2026-10-14", "close": "127.12"},
                {"date": "2026-10-15", "close": "128.12"},
                {"date": "2026-10-16", "close": "128.56"},
            ],
        }
    ],
}


def test_hsi_history_parses_value_history_pub(monkeypatch):
    """valueHistoryPub 日收盘 → 平K线 (open=high=low=close), 本地按窗口切片."""
    from tracker.providers import index as idx_mod

    calls = []
    monkeypatch.setattr(idx_mod, "_requests", _fake_hsi_requests(_HSI_PAYLOAD, calls))
    df = idx_mod._hsi_history(parse("IX.HSAHP"), "2026-10-15", None)
    assert list(df.columns) == ["date", "open", "high", "low", "close", "volume"]
    assert len(df) == 2  # 本地切片: 只保留 >= start_date
    assert df.iloc[-1]["close"] == pytest.approx(128.56)
    # 恒生不发布开高低: 平K线, 不虚构振幅
    row = df.iloc[-1]
    assert row["open"] == row["high"] == row["low"] == row["close"]
    assert (df["volume"] == 0.0).all()
    # 请求参数: 恒生内部指数代码 + 中文语言
    assert calls[0]["params"] == {
        "data": "valueHistoryPub",
        "language": "zh-cn",
        "indexCodes": "01044.00",
    }
    assert calls[0]["url"].endswith("/indexes/metadata/v2")


def test_hsi_history_rejects_empty_series(monkeypatch):
    """接口返回空序列必须报错, 不能产出空 DataFrame 静默通过."""
    from tracker.providers import index as idx_mod

    empty = {"code": "0", "message": "success", "data": [{"valueHistory": []}]}
    monkeypatch.setattr(idx_mod, "_requests", _fake_hsi_requests(empty, []))
    with pytest.raises(RuntimeError, match="空序列"):
        idx_mod._hsi_history(parse("IX.HSAHP"), "2025-01-01", None)


def test_hsi_history_rejects_error_code(monkeypatch):
    """恒生错误响应 (HTTP 400 / code != "0") 必须转成异常, 不静默返回空."""
    from tracker.providers import index as idx_mod

    # HTTP 层错误 (如 400 参数错误) 由 raise_for_status 先行抛出
    bad_status = {"type": "hiip:index360:aim:error:common_0406", "title": "Bad Request"}
    monkeypatch.setattr(
        idx_mod, "_requests", _fake_hsi_requests(bad_status, [], status=400)
    )
    with pytest.raises(RuntimeError, match="HTTP 400"):
        idx_mod._hsi_history(parse("IX.HSAHP"), "2025-01-01", None)

    # HTTP 200 但业务码非 "0"
    bad_code = {"code": "COMMON_0406", "message": "invalid query parameters"}
    monkeypatch.setattr(idx_mod, "_requests", _fake_hsi_requests(bad_code, []))
    with pytest.raises(RuntimeError, match="恒生接口返回异常"):
        idx_mod._hsi_history(parse("IX.HSAHP"), "2025-01-01", None)


def test_hsi_history_slices_end_date_inclusive(monkeypatch):
    """end_date 为闭区间: 结束日当天那根 K 线要保留."""
    from tracker.providers import index as idx_mod

    monkeypatch.setattr(idx_mod, "_requests", _fake_hsi_requests(_HSI_PAYLOAD, []))
    df = idx_mod._hsi_history(parse("IX.HSAHP"), "2026-10-14", "2026-10-15")
    assert [d.strftime("%Y-%m-%d") for d in df["date"]] == [
        "2026-10-14",
        "2026-10-15",
    ]


# ---------- Cameco 官网铀价源 ----------


_CAMECO_HTML = """
<html><body>
<table>
  <thead>
    <tr><th>Date</th><th>Uranium Spot Price</th><th>Long-term Uranium Price</th></tr>
  </thead>
  <tbody>
    <tr><td>1988/01/01</td><td>16.40</td><td></td></tr>
    <tr><td>2026/07/31</td><td>86.38</td><td>95.50</td></tr>
    <tr><td>2026/08/31</td><td>89.68</td><td>96.50</td></tr>
    <tr><td>2026/09/30</td><td>89.63</td><td></td></tr>
  </tbody>
</table>
</body></html>
"""


def _fake_text_requests(text, calls, status=200):
    class FakeRequests:
        @staticmethod
        def get(url, headers=None, timeout=None):
            calls.append({"url": url, "headers": headers, "timeout": timeout})
            return _FakeResp(None, status, text=text)

    return FakeRequests


def test_cameco_catalog_entries_parse_to_index_domain():
    """Cameco 铀价: 目录合法 + 统一带 cameco 路由字段 (无其它数据源)."""
    cameco_keys = [k for k, e in INDEX_CATALOG.items() if "cameco" in e]
    assert cameco_keys == ["URANIUM", "URANIUM_LT"]
    for key in cameco_keys:
        p = parse(f"IX.{key}")
        assert p.type == "index"
        assert p.market is Market.INDEX
        e = INDEX_CATALOG[key]
        assert not ({"ak", "yf", "ccement", "futures", "hsi"} & set(e))
        assert e["cameco"] in {"spot", "lt"}
        assert e.get("currency"), f"IX.{key} 缺少报价单位"


def test_cameco_source_chain_is_exclusive():
    """Cameco 铀价源链只有专属 cm 源 (月频无第二数据源)."""
    provider = IndexProvider()
    for key in ("URANIUM", "URANIUM_LT"):
        chains = provider.history_sources(parse(f"IX.{key}"), "2025-01-01", None)
        assert [f.__name__ for f in chains] == ["cm"]


def test_cameco_history_parses_spot_as_monthly_flat_kline(monkeypatch):
    """现货表 → 平K线; 日期统一到月末, 本地切片, 无成交量."""
    from tracker.providers import index as idx_mod

    calls = []
    monkeypatch.setattr(idx_mod, "_requests", _fake_text_requests(_CAMECO_HTML, calls))
    df = idx_mod._cameco_history(parse("IX.URANIUM"), "1988-01-01", "2026-08-31")
    assert list(df.columns) == ["date", "open", "high", "low", "close", "volume"]
    # 月初/月末混用的源日期统一成月末; end_date 闭区间不多取 9 月
    assert [d.strftime("%Y-%m-%d") for d in df["date"]] == [
        "1988-01-31",
        "2026-07-31",
        "2026-08-31",
    ]
    assert df.iloc[-1]["close"] == pytest.approx(89.68)
    row = df.iloc[-1]
    assert row["open"] == row["high"] == row["low"] == row["close"]
    assert (df["volume"] == 0.0).all()
    assert calls[0]["url"] == idx_mod._CAMECO_URL
    assert calls[0]["headers"] == idx_mod._CAMECO_HEADERS


def test_cameco_history_parses_long_term_series(monkeypatch):
    """长协序列独立选择, 缺失月份丢弃 (不能用现货补齐)."""
    from tracker.providers import index as idx_mod

    monkeypatch.setattr(idx_mod, "_requests", _fake_text_requests(_CAMECO_HTML, []))
    df = idx_mod._cameco_history(parse("IX.URANIUM_LT"), "2026-01-01", None)
    assert [d.strftime("%Y-%m-%d") for d in df["date"]] == [
        "2026-07-31",
        "2026-08-31",
    ]
    assert df.iloc[-1]["close"] == pytest.approx(96.50)


def test_cameco_history_rejects_missing_table(monkeypatch):
    """页面改版/无表格必须显式报错, 不能产出空 DataFrame 静默通过."""
    from tracker.providers import index as idx_mod

    monkeypatch.setattr(
        idx_mod,
        "_requests",
        _fake_text_requests("<html><body>no table</body></html>", []),
    )
    with pytest.raises(RuntimeError, match="未找到铀价表格"):
        idx_mod._cameco_history(parse("IX.URANIUM"), "2025-01-01", None)


def test_cameco_history_dedupes_duplicate_month(monkeypatch):
    """源站同一月份重复行只保留一条 (实测 2019-06 有两条相同记录)."""
    from tracker.providers import index as idx_mod

    html = """
    <html><body><table>
      <tr><th>Date</th><th>Uranium Spot Price</th><th>Long-term Uranium Price</th></tr>
      <tr><td>2025/01/01</td><td>10.00</td><td></td></tr>
      <tr><td>2025/01/31</td><td>11.00</td><td></td></tr>
    </table></body></html>
    """
    monkeypatch.setattr(idx_mod, "_requests", _fake_text_requests(html, []))
    df = idx_mod._cameco_history(parse("IX.URANIUM"), "2025-01-01", None)
    assert [d.strftime("%Y-%m-%d") for d in df["date"]] == ["2025-01-31"]
    assert df.iloc[0]["close"] == pytest.approx(11.00)


# ---------- FRED 宏观利差源 (国债倒挂 / 信用利差) ----------

_FRED_SERIES = {
    "US2Y": "DGS2",
    "US10Y2Y": "T10Y2Y",
    "US10Y3M": "T10Y3M",
    "IG_OAS": "BAMLC0A0CM",
    "BBB_OAS": "BAMLC0A4CBBB",
    "HY_OAS": "BAMLH0A0HYM2",
    "CCC_OAS": "BAMLH0A3HYC",
}


def test_fred_catalog_entries_parse_to_index_domain():
    """FRED 指数: 目录合法 + 统一带 fred 路由字段 + 单位为百分点."""
    fred_keys = [k for k, e in INDEX_CATALOG.items() if "fred" in e]
    assert fred_keys == list(_FRED_SERIES)
    for key, series in _FRED_SERIES.items():
        p = parse(f"IX.{key}")
        assert p.type == "index"
        assert p.market is Market.INDEX
        entry = INDEX_CATALOG[key]
        assert entry["fred"] == series
        assert entry["currency"] == "%"
        assert not (
            {"ak", "yf", "ccement", "futures", "hsi", "cameco", "ratio"} & set(entry)
        )


def test_fred_source_chain_is_exclusive():
    """FRED 指数源链只有专属 fr 源 (无第二数据源)."""
    provider = IndexProvider()
    for key in _FRED_SERIES:
        chains = provider.history_sources(parse(f"IX.{key}"), "2025-01-01", None)
        assert [f.__name__ for f in chains] == ["fr"]
        assert chains[0].__source_id__ == "fred"


def _fake_fred_requests(content, calls, status=200):
    class FakeRequests:
        @staticmethod
        def get(url, params=None, timeout=None):
            calls.append({"url": url, "params": params, "timeout": timeout})
            if isinstance(content, bytes):
                return _FakeResp(None, status, content=content)
            return _FakeResp(None, status, text=str(content))

    return FakeRequests


def _excel_serial(day: str) -> int:
    from datetime import date

    y, m, d = (int(x) for x in day.split("-"))
    return (date(y, m, d) - date(1899, 12, 30)).days


def _fred_xlsx(series: str = "BAMLH0A0HYM2", rows=None) -> bytes:
    """构造与 FRED fredgraph.xls 同结构的极简 XLSX (Daily sheet)."""
    import io as _io
    import zipfile as _zip

    if rows is None:
        rows = [
            (_excel_serial("2026-10-13"), "3.10"),
            (_excel_serial("2026-10-14"), None),
            (_excel_serial("2026-10-15"), "3.25"),
        ]
    shared = ["observation_date", series]
    data_rows = []
    for i, (serial, val) in enumerate(rows, start=2):
        if val is None:
            data_rows.append(
                f'<row r="{i}"><c r="A{i}"><v>{serial}</v></c></row>'
            )
        else:
            data_rows.append(
                f'<row r="{i}"><c r="A{i}"><v>{serial}</v></c>'
                f'<c r="B{i}"><v>{val}</v></c></row>'
            )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        '<row r="1"><c r="A1" t="s"><v>0</v></c>'
        '<c r="B1" t="s"><v>1</v></c></row>'
        + "".join(data_rows)
        + "</sheetData></worksheet>"
    ).encode("utf-8")
    strings = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        + "".join(f"<si><t>{s}</t></si>" for s in shared)
        + "</sst>"
    ).encode("utf-8")
    buf = _io.BytesIO()
    with _zip.ZipFile(buf, "w") as z:
        z.writestr("xl/sharedStrings.xml", strings)
        z.writestr("xl/worksheets/sheet2.xml", sheet)
    return buf.getvalue()


_FRED_XLSX = _fred_xlsx()


def test_fred_history_parses_xlsx_as_flat_kline(monkeypatch):
    """FRED XLSX → 平K线; 缺失单元格丢弃, end_date 闭区间, 本地再切一次."""
    from tracker.providers import index as idx_mod

    calls = []
    monkeypatch.setattr(idx_mod, "_requests", _fake_fred_requests(_FRED_XLSX, calls))
    df = idx_mod._fred_history(parse("IX.HY_OAS"), "2026-10-13", "2026-10-15")
    assert list(df.columns) == ["date", "open", "high", "low", "close", "volume"]
    assert [d.strftime("%Y-%m-%d") for d in df["date"]] == [
        "2026-10-13",
        "2026-10-15",
    ]
    assert df.iloc[-1]["close"] == pytest.approx(3.25)
    row = df.iloc[-1]
    assert row["open"] == row["high"] == row["low"] == row["close"]
    assert (df["volume"] == 0.0).all()
    assert calls[0]["url"] == idx_mod._FRED_GRAPH_URL
    assert calls[0]["url"].endswith("fredgraph.xls")
    assert calls[0]["params"] == {"id": "BAMLH0A0HYM2"}


def test_fred_history_rejects_empty_series(monkeypatch):
    """缺失值占满整个窗口必须显式报错, 不能产出空 DataFrame 静默通过."""
    from tracker.providers import index as idx_mod

    empty = _fred_xlsx(rows=[(_excel_serial("2026-10-13"), None)])
    monkeypatch.setattr(idx_mod, "_requests", _fake_fred_requests(empty, []))
    with pytest.raises(RuntimeError, match="空序列"):
        idx_mod._fred_history(parse("IX.HY_OAS"), "2026-10-01", None)


def test_fred_history_rejects_invalid_payload(monkeypatch):
    """端点异常页/限流页必须转成异常, 不能把 HTML 当行情解析."""
    from tracker.providers import index as idx_mod

    monkeypatch.setattr(
        idx_mod, "_requests", _fake_fred_requests("<html>error</html>", [])
    )
    with pytest.raises(RuntimeError, match="无法解析"):
        idx_mod._fred_history(parse("IX.HY_OAS"), "2026-10-01", None)


def test_fred_history_retries_intermittent_403(monkeypatch):
    """FRED/Akamai 间歇 403: 退避重试后成功, 不能一次 403 就向用户报错."""
    from tracker.providers import index as idx_mod

    calls, sleeps = [], []
    responses = [
        _FakeResp(None, 403, text="Access Denied"),
        _FakeResp(None, 200, content=_FRED_XLSX),
    ]

    class FakeRequests:
        @staticmethod
        def get(url, params=None, timeout=None):
            calls.append({"url": url, "params": params, "timeout": timeout})
            return responses[min(len(calls) - 1, len(responses) - 1)]

    monkeypatch.setattr(idx_mod, "_requests", FakeRequests)
    monkeypatch.setattr(idx_mod, "_fred_sleep", sleeps.append)
    df = idx_mod._fred_history(parse("IX.HY_OAS"), "2026-10-13", "2026-10-15")
    assert len(calls) == 2
    assert sleeps == [idx_mod._FRED_RETRY_DELAYS[0]]
    assert df.iloc[-1]["close"] == pytest.approx(3.25)


def test_fred_history_gives_up_after_max_403_retries(monkeypatch):
    """连续 403 用尽重试次数后仍按原状态抛错, 不无限重试或静默返回空."""
    from tracker.providers import index as idx_mod

    calls, sleeps = [], []

    class FakeRequests:
        @staticmethod
        def get(url, params=None, timeout=None):
            calls.append(url)
            return _FakeResp(None, 403, text="Access Denied")

    monkeypatch.setattr(idx_mod, "_requests", FakeRequests)
    monkeypatch.setattr(idx_mod, "_fred_sleep", sleeps.append)
    with pytest.raises(RuntimeError, match="HTTP 403"):
        idx_mod._fred_history(parse("IX.HY_OAS"), "2026-10-01", None)
    assert len(calls) == idx_mod._FRED_ATTEMPTS
    assert sleeps == list(idx_mod._FRED_RETRY_DELAYS)


_TREASURY_CSV = (
    'Date,"2 Yr","3 Mo","10 Yr"\n'
    "12/18/2026,4.81,4.42,4.98\n"
    "12/17/2026,4.75,4.35,4.90\n"
    "12/16/2026,,,4.80\n"
)


def test_fred_treasury_spreads_computed_from_treasury_csv(monkeypatch):
    """国债收益率/利差优先用财政部官方 CSV 自算, 不再依赖 FRED 端点."""
    from tracker.providers import index as idx_mod

    calls = []
    monkeypatch.setattr(
        idx_mod, "_requests", _fake_fred_requests(_TREASURY_CSV, calls)
    )
    df = idx_mod._fred_history(parse("IX.US10Y2Y"), "2026-12-16", "2026-12-18")
    assert [d.strftime("%Y-%m-%d") for d in df["date"]] == [
        "2026-12-17",
        "2026-12-18",
    ]
    assert df["close"].tolist() == pytest.approx([0.15, 0.17])
    assert calls[0]["url"] == idx_mod._TREASURY_CSV_URL
    assert len(calls) == 1


def test_fred_treasury_spread_10y3m_and_2y_from_treasury_csv(monkeypatch):
    from tracker.providers import index as idx_mod

    monkeypatch.setattr(idx_mod, "_requests", _fake_fred_requests(_TREASURY_CSV, []))
    spread = idx_mod._fred_history(parse("IX.US10Y3M"), "2026-12-17", "2026-12-17")
    assert spread["close"].tolist() == pytest.approx([0.55])
    level = idx_mod._fred_history(parse("IX.US2Y"), "2026-12-18", "2026-12-18")
    assert level["close"].tolist() == pytest.approx([4.81])


def test_fred_history_falls_back_to_fred_xlsx_when_treasury_fails(monkeypatch):
    """财政部 CSV 失败时仍回退 FRED XLSX 端点, 双源都能兜底."""
    from tracker.providers import index as idx_mod

    calls, sleeps = [], []

    class FakeRequests:
        @staticmethod
        def get(url, params=None, timeout=None):
            calls.append(url)
            if "daily-treasury-rates" in url:
                return _FakeResp(None, 403, text="Access Denied")
            return _FakeResp(None, 200, content=_FRED_XLSX)

    monkeypatch.setattr(idx_mod, "_requests", FakeRequests)
    monkeypatch.setattr(idx_mod, "_fred_sleep", sleeps.append)
    df = idx_mod._fred_history(parse("IX.US10Y2Y"), "2026-10-13", "2026-10-15")
    assert df["close"].tolist() == pytest.approx([3.10, 3.25])
    # 财政部重试耗尽后再打 FRED XLSX
    assert calls[:3] == [idx_mod._TREASURY_CSV_URL] * 2 + [idx_mod._FRED_GRAPH_URL]
    assert sleeps == [idx_mod._FRED_RETRY_DELAYS[0]]


# ---------- 负值序列 (国债倒挂) 的清洗与渲染 ----------


def _signed_index_frame() -> pd.DataFrame:
    """10Y-2Y 倒挂: 收盘从负值穿过 0 再到正值 (平K线)."""
    vals = [-0.40, -0.20, 0.0, 0.15]
    return pd.DataFrame(
        {
            "date": pd.date_range("2026-01-05", periods=4, freq="B"),
            "open": vals,
            "high": vals,
            "low": vals,
            "close": vals,
            "volume": 0.0,
        }
    )


def test_clean_ohlc_allows_nonpositive_only_when_requested():
    """利率/利差序列允许 0 与负值; 股票价格清洗默认仍拒绝 <=0."""
    from tracker.charting import clean_ohlc

    df = _signed_index_frame()
    assert len(clean_ohlc(df)) == 1  # 默认只保留 >0 的那一根
    assert len(clean_ohlc(df, allow_nonpositive=True)) == 4
    # 负值不破坏 OHLC 逻辑校验 (high/low 仍须包住开收盘)
    bad = df.copy()
    bad.loc[0, "high"] = -0.50
    out = clean_ohlc(bad, allow_nonpositive=True)
    assert len(out) == 3


def test_get_index_history_keeps_negative_fred_values(monkeypatch):
    """FRED 倒挂利差经 K线门面后仍保留负值, 不能被价格清洗静默删掉."""
    df = _signed_index_frame()

    def fake_get_history(symbol, months=12, start_date=None, end_date=None, **kw):
        return df.copy()

    monkeypatch.setattr("tracker.prices.get_history", fake_get_history)
    # start_date 走区间路径, 不写缓存, 避免污染同进程其它用例
    out = prices.get_index_history("IX.US10Y2Y", months=6, start_date="2026-01-01")
    assert out["close"].tolist() == pytest.approx([-0.40, -0.20, 0.0, 0.15])
    # 非 FRED 指数仍按股票口径清洗 (0 与负值属坏数据)
    out2 = prices.get_index_history("IX.DXY", months=6, start_date="2026-01-01")
    assert out2["close"].tolist() == pytest.approx([0.15])


def test_kline_payload_and_summary_keep_negative_values():
    """图表 payload 与区间统计同样要能在负区间工作 (倒挂段不被截断)."""
    from tracker import charting

    df = _signed_index_frame()
    payload = charting.kline_payload(
        df,
        "IX.US10Y2Y",
        allow_nonpositive=True,
        reference=0.0,
        reference_label="倒挂分界",
    )
    assert [c["close"] for c in payload["candles"]] == pytest.approx(
        [-0.40, -0.20, 0.0, 0.15]
    )
    assert payload["reference"] == pytest.approx(0.0)
    assert payload["referenceLabel"] == "倒挂分界"
    summary = charting.summarize_ohlc(df, allow_nonpositive=True)
    assert summary["period_low"] == pytest.approx(-0.40)
    assert summary["last_close"] == pytest.approx(0.15)
    # 首尾跨零时百分比涨跌没有意义 → None
    assert summary["change_pct"] is None


def test_resample_ohlc_keeps_negative_values():
    """周/月K重采样不能把负值区间丢掉, 聚合高低点仍须包含负值."""
    from tracker.charting import resample_ohlc

    df = _signed_index_frame()
    weekly = resample_ohlc(df, "weekly", allow_nonpositive=True)
    assert len(weekly) == 1
    assert weekly.iloc[0]["low"] == pytest.approx(-0.40)
    assert weekly.iloc[0]["close"] == pytest.approx(0.15)


def test_get_quotes_routes_index_to_explicit_error(monkeypatch):
    """IX.* 混入实时行情查询: 记入明确 errors, 不落入 global 域误查 yfinance."""
    import tracker.providers.orchestration as orch

    def no_batch(parsed):
        raise AssertionError("指数代码不得进入全球域批量行情")

    monkeypatch.setattr(orch, "_yahoo_batch", no_batch)
    monkeypatch.setattr(orch.cache_mod, "get_cached", lambda syms, ttl=300: {})
    monkeypatch.setattr(orch.cache_mod, "set_cached", lambda q: None)

    quotes, errors, notes = orch.get_quotes(["IX.DXY", "IX.VIX"])
    assert quotes == {}
    assert set(errors) == {"IX.DXY", "IX.VIX"}
    assert all("无实时行情" in msg for msg in errors.values())


def test_slice_range_end_date_is_inclusive_without_extra_day():
    """end_date 为闭区间: 不许多返回结束日次日那根 K 线."""
    from tracker.providers.index import _slice_range

    df = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=5, freq="D"),
            "open": [1.0] * 5,
            "high": [1.0] * 5,
            "low": [1.0] * 5,
            "close": [1.0] * 5,
        }
    )
    out = _slice_range(df, "2026-01-01", "2026-01-03")
    assert [d.strftime("%Y-%m-%d") for d in out["date"]] == [
        "2026-01-01",
        "2026-01-02",
        "2026-01-03",
    ]
    # 无 end_date: 取到最新
    out2 = _slice_range(df, "2026-01-04", None)
    assert len(out2) == 2


# ---------- K线门面 ----------


def _fake_history(symbol, months=12, start_date=None, end_date=None, **kw):
    idx = pd.date_range("2024-01-01", periods=30, freq="D")
    return pd.DataFrame(
        {
            "date": idx,
            "open": 1.0,
            "high": 1.2,
            "low": 0.9,
            "close": [1.0 + i * 0.01 for i in range(30)],
            "volume": 0.0,  # 指数无成交量
        }
    )


def test_kline_payload_keeps_real_volume():
    from tracker.charting import clean_ohlc, kline_payload

    df = _fake_history("AAPL")
    df["volume"] = 100.0
    payload = kline_payload(df, "AAPL", show_volume=True)
    assert len(payload["volume"]) == len(clean_ohlc(df))


def test_get_index_history_rejects_non_index_symbol():
    with pytest.raises(ValueError, match="不是指数代码"):
        prices.get_index_history("AAPL")


def test_get_index_history_routes_through_index_provider(monkeypatch):
    calls = []

    def fake_get_history(symbol, months=12, start_date=None, end_date=None, **kw):
        calls.append(symbol)
        return _fake_history(symbol)

    monkeypatch.setattr("tracker.prices.get_history", fake_get_history)
    df = prices.get_index_history("IX.DXY", months=6, refresh=True)
    assert calls == ["IX.DXY"]
    assert list(df.columns) == ["date", "open", "high", "low", "close", "volume"]


def test_index_history_one_canonical_cache_shared_across_months(monkeypatch):
    """12/24/60 月共用一份磁盘缓存本地切片; 仅超窗请求才扩窗重取."""
    from datetime import date, timedelta

    from tracker import cache as cache_mod

    ohlc_store = {}
    meta_store = {}
    get_ttls = []

    def fake_get_ohlc(key, months, ttl=None):
        get_ttls.append(ttl)
        return ohlc_store.get((key, months))

    def fake_set_ohlc(key, months, df):
        ohlc_store[(key, months)] = df.copy()

    def fake_get_json(key, ttl):
        return meta_store.get(key)

    def fake_set_json(key, value):
        meta_store[key] = value

    monkeypatch.setattr(prices.cache_mod, "get_ohlc_cached", fake_get_ohlc)
    monkeypatch.setattr(prices.cache_mod, "set_ohlc_cached", fake_set_ohlc)
    monkeypatch.setattr(prices.cache_mod, "get_json_cached", fake_get_json)
    monkeypatch.setattr(prices.cache_mod, "set_json_cached", fake_set_json)

    today = date.today()
    dates = pd.date_range(today - timedelta(days=3000), today, freq="B")
    full = pd.DataFrame(
        {
            "date": dates,
            "open": 1.0,
            "high": 1.0,
            "low": 1.0,
            "close": 1.0,
            "volume": 0.0,
        }
    )
    calls = []

    def fake_get_history(symbol, months=12, start_date=None, end_date=None, **kw):
        calls.append(months)
        cutoff = pd.Timestamp(today - timedelta(days=months * 31))
        return full[full["date"] >= cutoff].copy()

    monkeypatch.setattr(prices, "get_history", fake_get_history)

    d12 = prices.get_index_history("IX.DXY", months=12)
    # 首次请求至少预取 60 个月并落到统一 slot 0
    assert calls == [60]
    assert len(ohlc_store) == 1
    assert list(ohlc_store.keys())[0][1] == 0
    assert d12["date"].min() >= pd.Timestamp(today - timedelta(days=12 * 31))

    d24 = prices.get_index_history("IX.DXY", months=24)
    d60 = prices.get_index_history("IX.DXY", months=60)
    assert calls == [60]  # 不同月份范围都命中同一份缓存, 不再联网
    assert len(d12) < len(d24) < len(d60)
    assert len(d12) > 0
    assert set(get_ttls) == {cache_mod.INDEX_OHLC_TTL}
    assert cache_mod.INDEX_OHLC_TTL > cache_mod.OHLC_TTL

    # 请求超过已缓存 60 个月窗口才扩窗重取, 之后小范围仍命中扩窗后的缓存
    d90 = prices.get_index_history("IX.DXY", months=90)
    assert calls == [60, 90]
    assert len(d90) > len(d60)
    assert meta_store[next(iter(meta_store))] == 90
    prices.get_index_history("IX.DXY", months=12)
    assert calls == [60, 90]


# ---------- 绘图: 零成交量省略 ----------


def test_kline_payload_omits_all_zero_volume():
    from tracker.charting import kline_payload

    payload = kline_payload(_fake_history("IX.DXY"), "IX.DXY", show_volume=True)
    assert payload["volume"] == []


def test_kline_payload_keeps_real_volume_with_positive_volume():
    from tracker.charting import clean_ohlc, kline_payload

    df = _fake_history("AAPL")
    df["volume"] = 100.0
    payload = kline_payload(df, "AAPL", show_volume=True)
    assert len(payload["volume"]) == len(clean_ohlc(df))


# ---------- 目录分组 (CLI --list / UI 下拉的唯一数据源) ----------


def test_index_groups_cover_whole_catalog():
    """分组必须覆盖全部目录条目且无重复: 新增指数只允许经 INDEX_GROUPS 加入."""
    from tracker.symbols import INDEX_GROUPS, index_groups

    grouped = [k for keys in index_groups().values() for k in keys]
    assert sorted(grouped) == sorted(INDEX_CATALOG)
    assert len(grouped) == len(set(grouped))
    assert set(INDEX_GROUPS) == set(index_groups())


def test_ratio_presets_reference_known_usd_indices():
    """金银比/金油比预设: 两条腿必须是已收录指数, 且同用美元报价."""
    from tracker import index_ratios

    labels = [p.label for p in index_ratios.RATIO_PRESETS]
    assert labels == ["金银比", "金油比"]
    for preset in index_ratios.RATIO_PRESETS:
        assert preset.numerator in {f"IX.{k}" for k in INDEX_CATALOG}
        assert preset.denominator in {f"IX.{k}" for k in INDEX_CATALOG}
        assert preset.numerator != preset.denominator
        # 比率不引入汇率调整: 两条腿都以美元计价
        assert "美元" in INDEX_CATALOG[preset.numerator[3:]]["currency"]
        assert "美元" in INDEX_CATALOG[preset.denominator[3:]]["currency"]
        # 同时提供可像普通指数一样查询的派生代码
        code = index_ratios.DERIVED_INDEX_BY_PRESET[preset.key]
        assert INDEX_CATALOG[code[3:]]["ratio"] == preset.key
        assert index_ratios.preset_for_index(code) is preset


def test_ratio_catalog_entries_use_exclusive_ratio_source():
    """派生比率指数 (IX.GOLDSILVER/IX.GOLDOIL): 目录合法且只走 ratio 源."""
    ratio_keys = [k for k, e in INDEX_CATALOG.items() if "ratio" in e]
    assert ratio_keys == ["GOLDSILVER", "GOLDOIL"]
    for key in ratio_keys:
        p = parse(f"IX.{key}")
        assert p.type == "index"
        assert p.market is Market.INDEX
        entry = INDEX_CATALOG[key]
        assert not ({"ak", "yf", "ccement", "futures", "hsi", "cameco"} & set(entry))
        chains = IndexProvider().history_sources(p, "2025-01-01", None)
        assert [f.__name__ for f in chains] == ["rt"]


def test_ratio_history_builds_flat_ohlc(monkeypatch):
    """派生比率: 两条腿相除 → 平K线 (open=high=low=close), 供指数页/CLI 直接查询."""
    from tracker.providers import index as idx_mod

    dates = pd.date_range("2025-01-01", periods=3, freq="D")

    def _flat(vals):
        return pd.DataFrame(
            {
                "date": dates,
                "open": vals,
                "high": vals,
                "low": vals,
                "close": vals,
                "volume": 0.0,
            }
        )

    def fake_yf(p, start_date, end_date=None):
        return {
            "IX.XAU": _flat([2000.0, 2010.0, 2020.0]),
            "IX.XAG": _flat([20.0, 20.0, 20.0]),
        }[p.yahoo]

    monkeypatch.setattr(idx_mod, "_yf_history", fake_yf)
    df = idx_mod._ratio_history(parse("IX.GOLDSILVER"), "2025-01-01", None)
    assert list(df.columns) == ["date", "open", "high", "low", "close", "volume"]
    assert df["close"].tolist() == pytest.approx([100.0, 100.5, 101.0])
    assert (df["open"] == df["high"]).all()
    assert (df["high"] == df["low"]).all()
    assert (df["low"] == df["close"]).all()
    assert (df["volume"] == 0).all()


def test_build_ratio_curve_uses_preset_legs():
    """预设计算走 build_ratio_series: 返回可直接挂到 K线 overlay 的 payload."""
    from tracker import index_ratios

    dates = pd.date_range("2025-01-01", periods=5, freq="D")

    def _flat(vals):
        return pd.DataFrame(
            {
                "date": dates,
                "open": vals,
                "high": vals,
                "low": vals,
                "close": vals,
                "volume": 0.0,
            }
        )

    frames = {
        "IX.XAU": _flat([2000.0, 2010.0, 2020.0, 2030.0, 2040.0]),
        "IX.XAG": _flat([20.0, 20.0, 20.0, 20.0, 20.0]),
    }
    curve = index_ratios.build_ratio_curve(frames, "gold_silver")
    assert curve["name"] == "IX.XAU / IX.XAG"
    assert curve["numerator"] == "IX.XAU"
    assert curve["denominator"] == "IX.XAG"
    assert curve["data"][0]["value"] == pytest.approx(100.0)
    assert curve["mean"] == pytest.approx(101.0, abs=1e-3)

    with pytest.raises(ValueError, match="未知的比率预设"):
        index_ratios.build_ratio_curve(frames, "missing")


def test_oas_overlay_presets_reference_known_credit_indices():
    """OAS 叠加预设: 必须指向已收录的 FRED 指数, 且下拉标签不重名."""
    from tracker import index_overlays

    assert [p.symbol for p in index_overlays.OAS_PRESETS] == [
        "IX.IG_OAS",
        "IX.BBB_OAS",
        "IX.HY_OAS",
        "IX.CCC_OAS",
    ]
    for preset in index_overlays.OAS_PRESETS:
        entry = INDEX_CATALOG[preset.symbol[3:]]
        assert "fred" in entry
        assert preset.unit == "%"
        assert index_overlays.series_preset_for_index(preset.symbol) is preset
        assert index_overlays.series_preset_for_label(preset.label) is preset

    labels = index_overlays.overlay_option_labels()
    assert labels[0] == "无"
    assert len(labels) == len(set(labels))
    assert "金银比" in labels and "金油比" in labels


def test_build_series_overlay_aligns_clips_and_prefix_fills():
    """OAS 叠加: 主图日期不足/超出指标区间时按 ≤ 当日对齐并截断."""
    from tracker import index_overlays

    preset = index_overlays.series_preset_for_label("美国高收益信用利差 (HY OAS)")
    assert preset is not None
    main = pd.DataFrame(
        {
            "date": pd.date_range("2025-01-01", periods=6, freq="D"),
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "volume": 0.0,
        }
    )
    # 指标从 01-02 开始、01-05 结束; 01-03 无观测 → 沿用 01-02 的值
    series = pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-01-02", "2025-01-04", "2025-01-05"]),
            "open": [4.0, 5.0, 6.0],
            "high": [4.0, 5.0, 6.0],
            "low": [4.0, 5.0, 6.0],
            "close": [4.0, 5.0, 6.0],
            "volume": 0.0,
        }
    )
    overlay = index_overlays.build_series_overlay(main, series, preset)
    assert overlay["symbol"] == "IX.HY_OAS"
    assert overlay["unit"] == "%"
    assert overlay["precision"] == 2
    assert [p["time"] for p in overlay["data"]] == [
        "2025-01-02",
        "2025-01-03",
        "2025-01-04",
        "2025-01-05",
    ]
    assert [p["value"] for p in overlay["data"]] == [4.0, 4.0, 5.0, 6.0]
    assert overlay["mean"] == pytest.approx(4.75)

    no_overlap = series.assign(date=series["date"] + pd.Timedelta(days=30))
    with pytest.raises(ValueError, match="无交集"):
        index_overlays.build_series_overlay(main, no_overlap, preset)


def test_index_catalog_flattening_preserves_entries():
    """平铺目录条目与分组定义完全一致 (派生不丢字段)."""
    from tracker.symbols import INDEX_GROUPS

    for group, entries in INDEX_GROUPS.items():
        for key, entry in entries.items():
            assert INDEX_CATALOG[key] == entry
            assert index_label(key) == entry["name"]


def test_index_kline_list_prints_groups(capsys):
    """--list 按分组输出, 每组含组名与全部成员."""
    from tracker.symbols import index_groups
    from tracker.cli.index_kline import print_index_catalog

    print_index_catalog()
    out = capsys.readouterr().out
    for group, keys in index_groups().items():
        assert f"[{group}]" in out
        for key in keys:
            assert f"IX.{key}" in out


def test_index_kline_list_json_machine_readable(capsys):
    """--list --json 输出可解析 JSON: total 与逐条 code/name/group 对得上."""
    import json as _json

    from tracker.cli.index_kline import print_index_catalog

    print_index_catalog(as_json=True)
    data = _json.loads(capsys.readouterr().out)
    assert data["total"] == len(INDEX_CATALOG)
    assert len(data["indices"]) == len(INDEX_CATALOG)
    by_code = {e["code"]: e for e in data["indices"]}
    assert by_code["IX.DXY"]["group"] == "美元/利率"
    assert by_code["IX.CEMPI"]["group"] == "水泥网"
    for e in data["indices"]:
        assert e["code"].startswith("IX.")
        assert e["name"] == index_label(e["key"])


def test_infer_native_period_and_available_periods():
    """数据驱动粒度推断: 日频→三级可选, 周K原生数据→日K不可选 (通用兜底)."""
    from tracker import charting

    daily = _fake_index_history_df(freq="D", n=30)
    weekly = _fake_index_history_df(freq="7D", n=12)
    assert charting.infer_native_period(daily) == "daily"
    assert charting.infer_native_period(weekly) == "weekly"
    # 重采样只能单向变粗: 细于原生粒度的周期不可选
    assert charting.available_periods("daily") == ["daily", "weekly", "monthly"]
    assert charting.available_periods("weekly") == ["weekly", "monthly"]
    assert charting.available_periods("monthly") == ["monthly"]
    # 请求细于原生 → 降级; 匹配或更粗 → 保持请求
    assert charting.resolve_period(weekly, "daily") == "weekly"
    assert charting.resolve_period(weekly, "weekly") == "weekly"
    assert charting.resolve_period(weekly, "monthly") == "monthly"
    assert charting.resolve_period(daily, "daily") == "daily"
    # 样本不足 (无法推断) 按 daily 放行, 不虚构降级
    tiny = _fake_index_history_df(freq="D", n=2)
    assert charting.resolve_period(tiny, "daily") == "daily"


def _fake_index_history_df(freq: str, n: int) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=n, freq=freq)
    return pd.DataFrame(
        {
            "date": idx,
            "open": 1.0,
            "high": 1.2,
            "low": 0.9,
            "close": [1.0 + i * 0.01 for i in range(n)],
            "volume": 0.0,
        }
    )


def test_us3m_in_catalog_and_us02y_removed():
    assert "US3M" in INDEX_CATALOG
    assert "US02Y" not in INDEX_CATALOG
    assert INDEX_CATALOG["US3M"]["yf"] == "^IRX"


def test_cn_indices_have_yf_fallback_code():
    from tracker.symbols import INDEX_CATALOG

    for key, entry in INDEX_CATALOG.items():
        if "ak" in entry:
            assert entry.get("yf"), f"IX.{key} 声明 akshare 优先但没有 yfinance 兜底代码"


# ---------- 现成 ERP / 股债利差 (单序列, 非两条腿组装) ----------


def test_erp_catalog_entries_parse_to_index_domain():
    erp_keys = [k for k, e in INDEX_CATALOG.items() if "erp" in e]
    assert erp_keys == ["CSI300_ERP", "SP500_ERP"]
    for key in erp_keys:
        p = parse(f"IX.{key}")
        assert p.type == "index"
        assert p.market is Market.INDEX
        entry = INDEX_CATALOG[key]
        assert not (
            {"ak", "yf", "ccement", "futures", "hsi", "cameco", "fred", "ratio"}
            & set(entry)
        )
        assert entry["currency"] == "%"


def test_erp_source_chain_is_exclusive():
    provider = IndexProvider()
    for key in ("CSI300_ERP", "SP500_ERP"):
        chains = provider.history_sources(parse(f"IX.{key}"), "2025-01-01", None)
        assert [f.__name__ for f in chains] == ["er"]
        assert chains[0].__source_id__ == "erp"


def test_index_allows_nonpositive_only_for_spreads_and_erp():
    from tracker.symbols import index_allows_nonpositive

    assert index_allows_nonpositive("US10Y2Y")
    assert index_allows_nonpositive("CSI300_ERP")
    assert index_allows_nonpositive("SP500_ERP")
    assert not index_allows_nonpositive("DXY")
    assert not index_allows_nonpositive("CSI300")


def test_lg_erp_rows_uses_public_token_and_page_csrf(monkeypatch):
    """乐咕 API: token=md5(日期) + 页面 CSRF, 免登录; 代码错位会拿到别的利差."""
    from tracker.providers import index as idx_mod

    calls = []

    class Resp(_FakeResp):
        cookies = {}

    class FakeSession:
        def get(self, url, **kwargs):
            calls.append({"url": url, "kwargs": kwargs})
            if url == idx_mod._LG_ERP_PAGE:
                return Resp(None, text='<meta name="_csrf" content="csrf-xyz">')
            return Resp({"data": [{"date": "2026-12-04", "peSpread": 0.0631}]})

    class FakeRequests:
        @staticmethod
        def Session():
            return FakeSession()

    monkeypatch.setattr(idx_mod, "_requests", FakeRequests)
    rows = idx_mod._lg_erp_rows()
    assert rows[0]["peSpread"] == pytest.approx(0.0631)
    assert calls[0]["url"] == idx_mod._LG_ERP_PAGE
    assert calls[1]["url"] == idx_mod._LG_ERP_URL
    assert calls[1]["kwargs"]["params"]["code"] == "000300.SH"
    assert len(calls[1]["kwargs"]["params"]["token"]) == 32  # md5 hex
    assert calls[1]["kwargs"]["headers"]["X-CSRF-Token"] == "csrf-xyz"


def test_lg_erp_rows_rejects_missing_csrf(monkeypatch):
    from tracker.providers import index as idx_mod

    class FakeRequests:
        @staticmethod
        def Session():
            class S:
                def get(self, url, **kwargs):
                    return _FakeResp(None, text="<html>拦截页</html>")

            return S()

    monkeypatch.setattr(idx_mod, "_requests", FakeRequests)
    with pytest.raises(RuntimeError, match="_csrf"):
        idx_mod._lg_erp_rows()


def test_lg_erp_history_converts_pe_spread_to_percentage_points(monkeypatch):
    """peSpread 小数 ×100 → 百分点; 平K线, 重复日期保留最后一条, 窗口本地切."""
    from tracker.providers import index as idx_mod

    rows = [
        {"date": "2026-12-02", "peSpread": 0.0610},
        {"date": "2026-12-03", "peSpread": 0.0620},
        {"date": "2026-12-04", "peSpread": 0.0631},
        {"date": "2026-12-04", "peSpread": 0.0632},
    ]
    monkeypatch.setattr(idx_mod, "_lg_erp_rows", lambda: rows)
    df = idx_mod._lg_erp_history(parse("IX.CSI300_ERP"), "2026-12-03", None)
    assert list(df.columns) == ["date", "open", "high", "low", "close", "volume"]
    assert [d.strftime("%Y-%m-%d") for d in df["date"]] == [
        "2026-12-03",
        "2026-12-04",
    ]
    assert df["close"].tolist() == pytest.approx([6.20, 6.32])
    assert (df["open"] == df["close"]).all()
    assert (df["high"] == df["low"]).all()
    assert (df["volume"] == 0).all()

    monkeypatch.setattr(idx_mod, "_lg_erp_rows", lambda: [])
    with pytest.raises(RuntimeError, match="缺少必要字段"):
        idx_mod._lg_erp_history(parse("IX.CSI300_ERP"), "2026-12-01", None)


_ERP_CSV = (
    "date,earnings_yield,treasury_10y,equity_risk_premium\n"
    "2026-10-01,3.82,4.10,-0.28\n"
    "2026-11-01,.,.,.\n"
    "2026-12-01,3.99,5.07,-1.08\n"
)


def test_erp_csv_history_parses_negative_values(monkeypatch):
    """eco3min CSV → 平K线; 缺失值丢弃, 负 ERP 原样保留, end_date 闭区间."""
    from tracker.providers import index as idx_mod

    calls = []
    monkeypatch.setattr(idx_mod, "_requests", _fake_fred_requests(_ERP_CSV, calls))
    df = idx_mod._erp_csv_history(
        parse("IX.SP500_ERP"), "2026-10-01", "2026-12-01"
    )
    assert list(df.columns) == ["date", "open", "high", "low", "close", "volume"]
    assert [d.strftime("%Y-%m-%d") for d in df["date"]] == [
        "2026-10-01",
        "2026-12-01",
    ]
    assert df["close"].tolist() == pytest.approx([-0.28, -1.08])
    row = df.iloc[-1]
    assert row["open"] == row["high"] == row["low"] == row["close"]
    assert calls[0]["url"] == idx_mod._ERP_CSV_URL

    monkeypatch.setattr(
        idx_mod,
        "_requests",
        _fake_fred_requests("date,equity_risk_premium\n2026-10-01,.\n", []),
    )
    with pytest.raises(RuntimeError, match="空序列"):
        idx_mod._erp_csv_history(parse("IX.SP500_ERP"), "2026-10-01", None)


def test_erp_presets_reference_known_indices_and_overlay_labels():
    from tracker import index_erp, index_overlays

    assert [p.symbol for p in index_erp.ERP_PRESETS] == [
        "IX.CSI300_ERP",
        "IX.SP500_ERP",
    ]
    for preset in index_erp.ERP_PRESETS:
        entry = INDEX_CATALOG[preset.symbol[3:]]
        assert entry["erp"] == preset.key
        assert entry["currency"] == "%"
        assert index_erp.preset_for_index(preset.symbol) is preset
        assert index_erp.preset_for_label(preset.label) is preset
    labels = index_overlays.overlay_option_labels()
    assert labels[0] == "无"
    assert len(labels) == len(set(labels))
    assert set(index_erp.overlay_labels()) <= set(labels)


def test_build_series_overlay_accepts_erp_preset_with_negative_values():
    from tracker import index_erp, index_overlays

    preset = index_erp.preset_for_index("IX.SP500_ERP")
    assert preset is not None
    main = _fake_index_history_df(freq="D", n=4)
    series = pd.DataFrame(
        {
            "date": main["date"],
            "open": [-0.5, -0.2, 0.1, 0.4],
            "high": [-0.5, -0.2, 0.1, 0.4],
            "low": [-0.5, -0.2, 0.1, 0.4],
            "close": [-0.5, -0.2, 0.1, 0.4],
            "volume": 0.0,
        }
    )
    overlay = index_overlays.build_series_overlay(main, series, preset)
    assert overlay["symbol"] == "IX.SP500_ERP"
    assert overlay["unit"] == "%"
    assert [p["value"] for p in overlay["data"]] == [-0.5, -0.2, 0.1, 0.4]


def test_get_index_history_keeps_negative_erp_values(monkeypatch):
    df = _signed_index_frame()

    def fake_get_history(symbol, months=12, start_date=None, end_date=None, **kw):
        return df.copy()

    monkeypatch.setattr("tracker.prices.get_history", fake_get_history)
    out = prices.get_index_history(
        "IX.CSI300_ERP", months=6, start_date="2026-01-01"
    )
    assert out["close"].tolist() == pytest.approx([-0.40, -0.20, 0.0, 0.15])
