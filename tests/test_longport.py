"""长桥 (LongPort) provider 单测: 符号映射 / 配置 / 降级 / 行情与历史接线 / 持仓导入.

不联网: SDK 层全部用假对象替换; 真实网络行为由 smoke 覆盖。
"""

from datetime import date, datetime
import json
from decimal import Decimal
import os
from types import SimpleNamespace
import time
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from tracker import importer, longport as lp
from tracker.providers import orchestration as orch
from tracker.symbols import parse


# ---------------------------------------------------------------------------
# 代码映射
# ---------------------------------------------------------------------------


def test_yahoo_to_longport_roundtrip():
    cases = [
        ("0700.HK", "700.HK"),
        ("600519.SS", "600519.SH"),
        ("000001.SZ", "000001.SZ"),
        ("AAPL", "AAPL.US"),
        # 美股类别股/优先股: Yahoo 连字符 → 长桥点分 (SDK 侧只认 TAP.A.US 形态)
        ("BRK-B", "BRK.B.US"),
        ("WFC-PL", "WFC.PR.L.US"),
    ]
    for yahoo, expected in cases:
        got = lp.yahoo_to_longport(yahoo)
        assert got == expected, yahoo
        assert lp.longport_to_yahoo(expected) == yahoo, expected


def test_yahoo_to_longport_unsupported_markets():
    # 长桥不支持德英加澳与北交所
    for sym in ("SAP.DE", "BP.L", "RY.TO", "BHP.AX", "830799.BJ"):
        assert lp.yahoo_to_longport(sym) is None, sym


def test_longport_to_yahoo_hk_zero_padding():
    assert lp.longport_to_yahoo("700.HK") == "0700.HK"
    assert lp.longport_to_yahoo("5.HK") == "0005.HK"
    assert lp.longport_to_yahoo("8083.HK") == "8083.HK"


def test_longport_to_yahoo_us_and_unknown():
    assert lp.longport_to_yahoo("AAPL.US") == "AAPL"
    assert lp.longport_to_yahoo("AAPL") is None  # 缺 region 不是合法长桥代码
    assert lp.longport_to_yahoo("XXX.DD") is None


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


def test_load_config_falls_back_to_example(tmp_path, monkeypatch):
    monkeypatch.setattr(lp, "DEFAULT_CONFIG", tmp_path / "nope.json")
    monkeypatch.delenv("LONGPORT_CONFIG", raising=False)
    cfg = lp.load_config()
    assert cfg["auth"] == "oauth"
    assert cfg["callback_port"] == 60355


def test_load_config_real_overrides_example(tmp_path, monkeypatch):
    real = tmp_path / "longport.json"
    real.write_text(
        '{"auth": "apikey", "app_key": "K", "app_secret": "S", "access_token": "T", "_comment": "x"}'
    )
    cfg = lp.load_config(real)
    assert cfg["auth"] == "apikey"
    assert cfg["app_key"] == "K"
    assert "_comment" not in cfg


def test_build_config_apikey_missing_credentials(tmp_path, monkeypatch):
    real = tmp_path / "longport.json"
    real.write_text('{"auth": "apikey"}')
    with patch.object(lp, "load_config", return_value=lp.load_config(real)):
        with pytest.raises(RuntimeError, match="app_key"):
            lp.build_config()


def test_build_config_oauth_placeholder_fast_fails(tmp_path):
    # 模板占位 client_id 必须快速报错, 绝不能发起阻塞式授权流
    cfg = lp.load_config(lp.EXAMPLE_CONFIG)
    with pytest.raises(RuntimeError, match="client_id"):
        lp.build_config(cfg)


def test_build_config_oauth_without_token_fails_fast(tmp_path, monkeypatch):
    """取数路径缺 token 时必须立即报未登录, 不能启动阻塞式浏览器授权."""
    monkeypatch.setenv("HOME", str(tmp_path))
    real = tmp_path / "longport.json"
    real.write_text('{"auth": "oauth", "client_id": "cid-123"}', encoding="utf-8")
    called = {"oauth": False}
    monkeypatch.setattr(
        lp, "oauth_login", lambda cfg: called.__setitem__("oauth", True)
    )
    with pytest.raises(RuntimeError, match="尚未登录"):
        lp.build_config(lp.load_config(real))
    assert called["oauth"] is False


def test_build_config_oauth_uses_cached_token(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(lp, "sdk_package_name", lambda: "longbridge")
    token = tmp_path / ".longbridge" / "openapi" / "tokens" / "cid-123"
    token.parent.mkdir(parents=True)
    token.write_text("{}", encoding="utf-8")
    real = tmp_path / "longport.json"
    real.write_text('{"auth": "oauth", "client_id": "cid-123"}', encoding="utf-8")
    monkeypatch.setattr(lp, "oauth_login", lambda cfg: "oauth-token")
    monkeypatch.setattr(
        lp,
        "_sdk",
        lambda: SimpleNamespace(
            Config=SimpleNamespace(from_oauth=lambda oauth, **kw: ("cfg", oauth)),
            Language=SimpleNamespace(ZH_CN=1, ZH_HK=2, EN=3),
        ),
    )
    assert lp.build_config(lp.load_config(real)) == ("cfg", "oauth-token")


def test_oauth_token_cached_accepts_longbridge_cli_path(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(lp, "sdk_package_name", lambda: "longbridge")
    token = tmp_path / ".longbridge" / "openapi" / "tokens" / "cid-123"
    token.parent.mkdir(parents=True)
    token.write_text("{}", encoding="utf-8")

    assert lp.oauth_token_cached("cid-123") is True


def test_oauth_token_cached_ignores_legacy_longport_token(tmp_path, monkeypatch):
    # 不复用旧 longport SDK 的 token: 新 SDK 需自己走一次授权
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(lp, "sdk_package_name", lambda: "longbridge")
    old = tmp_path / ".longport" / "openapi" / "tokens" / "cid-123"
    old.parent.mkdir(parents=True)
    old.write_text("{}", encoding="utf-8")

    assert lp.oauth_token_cached("cid-123") is False


def test_oauth_token_cached_uses_longport_path_on_legacy_sdk(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(lp, "sdk_package_name", lambda: "longport")
    old = tmp_path / ".longport" / "openapi" / "tokens" / "cid-123"
    old.parent.mkdir(parents=True)
    old.write_text("{}", encoding="utf-8")

    assert lp.oauth_token_cached("cid-123") is True


def test_oauth_login_does_not_link_legacy_token(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    old = tmp_path / ".longport" / "openapi" / "tokens" / "cid-123"
    old.parent.mkdir(parents=True)
    old.write_text("{}", encoding="utf-8")

    class Builder:
        def __init__(self, client_id, port):
            self.client_id = client_id
            self.port = port

        def build(self, on_open_url):
            return "oauth-token"

    fake_sdk = SimpleNamespace(
        __name__="longbridge.openapi",
        OAuthBuilder=Builder,
    )
    monkeypatch.setattr(lp, "_sdk", lambda: fake_sdk)
    monkeypatch.setattr(lp, "sdk_package_name", lambda: "longbridge")

    assert lp.oauth_login({"client_id": "cid-123", "callback_port": 60355}) == "oauth-token"
    assert not (tmp_path / ".longbridge" / "openapi" / "tokens" / "cid-123").exists()


def test_build_config_unknown_auth(tmp_path):
    real = tmp_path / "longport.json"
    real.write_text('{"auth": "basic"}')
    with pytest.raises(RuntimeError, match="未知认证方式"):
        lp.build_config(lp.load_config(real))


def test_build_config_endpoint_overrides(tmp_path):
    """longport.json 里的 http_url/quote_ws_url/trade_ws_url 必须透传 SDK Config."""
    real = tmp_path / "longport.json"
    real.write_text(
        json.dumps(
            {
                "auth": "apikey",
                "app_key": "K",
                "app_secret": "S",
                "access_token": "T",
                "http_url": "https://openapi.longportapp.com",
                "quote_ws_url": "wss://openapi-quote.longportapp.com",
                "trade_ws_url": "wss://openapi-trade.longportapp.com",
            }
        )
    )
    captured = {}

    class _FakeConfig:
        @staticmethod
        def from_apikey(app_key, app_secret, access_token, **kwargs):
            captured.update(kwargs)
            return object()

    with patch.object(
        lp,
        "_sdk",
        return_value=SimpleNamespace(
            Config=_FakeConfig, Language=SimpleNamespace(ZH_CN=1, ZH_HK=2, EN=3)
        ),
    ):
        lp.build_config(lp.load_config(real))
    assert captured["http_url"] == "https://openapi.longportapp.com"
    assert captured["quote_ws_url"] == "wss://openapi-quote.longportapp.com"
    assert captured["trade_ws_url"] == "wss://openapi-trade.longportapp.com"


# ---------------------------------------------------------------------------
# 行情 / 历史 (SDK 假对象)
# ---------------------------------------------------------------------------


def _fake_sdk(api=None):
    """monkeypatch lp._sdk 返回指定 openapi 模块替身."""
    return patch.object(lp, "_sdk", return_value=api)


def test_get_quotes_longport_unavailable_without_config(monkeypatch, tmp_path):
    # 未配置 (无 client_id) → 快速降级: ({}, reason), 绝不挂起
    monkeypatch.delenv("LONGPORT_CONFIG", raising=False)
    monkeypatch.setattr(lp, "DEFAULT_CONFIG", tmp_path / "nope.json")
    quotes, reason = lp.get_quotes_longport([parse("AAPL"), parse("0700.HK")])
    assert quotes == {}
    assert isinstance(reason, str) and reason


def test_currency_for_hk_counters():
    """港股多柜台币种兜底: 人民币柜台 (8 开头 5 位) → CNY, 美元柜台不猜.

    美元柜台 (09070.HK 平安香港高息-U / 09188.HK 华夏沪深三百-U) 经 normalize 剥
    前导零后与港币主板代码同形 (9070.HK vs 9988.HK 阿里 / 9888.HK 百度), 按形态
    猜必错其一, 故兜底不猜 USD —— 权威币种走 static_info.currency / IBKR
    contract.currency / yfinance 自报。原正则 `^9\\d{4}\\.HK$` 的号段在港交所不
    存在, 从未命中过; `^9\\d{3}` 则会把阿里/百度误判成 USD (~7.8 倍错误)。
    形态规则收口在 symbols.parse, 这里只验证两者同口径。
    """
    # 人民币柜台: 8 开头 5 位, 号段专用
    assert lp._currency_for("82318.HK") == "CNY"  # 中国平安-R
    assert lp._currency_for("80737.HK") == "CNY"  # 湾区发展-R (首只双币双股)
    assert lp._currency_for("83188.HK") == "CNY"  # 华夏沪深三百-R
    # 港币主柜台 (含 9 开头四位) 一律 HKD
    assert lp._currency_for("0700.HK") == "HKD"  # 腾讯
    assert lp._currency_for("9988.HK") == "HKD"  # 阿里: 9 开头但不是美元柜台
    assert lp._currency_for("9888.HK") == "HKD"  # 百度
    assert lp._currency_for("8083.HK") == "HKD"  # GEM 08083 有赞: 4 位, 非柜台
    # 美元柜台: 兜底不猜 (拼错方向比不猜更贵)
    assert lp._currency_for("9070.HK") == "HKD"  # 平安香港高息-U
    assert lp._currency_for("9188.HK") == "HKD"  # 华夏沪深三百-U
    assert lp._currency_for("9804.HK") == "HKD"  # PP越南-U
    # 非港股走 parse 的市场默认
    assert lp._currency_for("AAPL") == "USD"
    assert lp._currency_for("600519.SS") == "CNY"
    # 与 parse 同口径: 形态判定只有一处, 不会在两模块间漂移
    for sym in ("82318.HK", "83188.HK", "0700.HK", "9988.HK", "9070.HK", "AAPL"):
        assert lp._currency_for(sym) == parse(sym).currency, sym


def test_get_quotes_longport_hk_counters_without_static_info(monkeypatch):
    """static_info 整体缺失 ( degraded ) 时: 人民币柜台仍判 CNY, 美元柜台不猜.

    同一批里 82318.HK (RMB 柜台) / 9070.HK (09070.HK 平安香港高息-U, USD 成交) /
    9988.HK (阿里, HKD 成交) 必须分别落 CNY / HKD / HKD —— 美元柜台与港币主板
    代码同形, 兜底只能取市场默认 HKD, 绝不能为抓美元柜台把阿里一起猜成 USD。
    """

    class FakeCtx:
        def quote(self, symbols):
            assert list(symbols) == ["82318.HK", "9070.HK", "9988.HK"]
            return [
                SimpleNamespace(
                    symbol=s,
                    last_done=Decimal("10.0"),
                    prev_close=Decimal("9.0"),
                )
                for s in symbols
            ]

        def calc_indexes(self, symbols, indexes):
            return []

    with patch.object(lp, "_get_quote_ctx", return_value=FakeCtx()):
        quotes, reason = lp.get_quotes_longport(
            [parse("82318.HK"), parse("09070.HK"), parse("9988.HK")]
        )
    assert reason is None
    assert quotes["82318.HK"].currency == "CNY"
    assert quotes["9070.HK"].currency == "HKD"  # 不猜 USD (权威源缺失时)
    assert quotes["9988.HK"].currency == "HKD"


def test_get_quotes_longport_maps_and_skips_unsupported(monkeypatch):
    captured = {}

    class FakeCtx:
        def quote(self, symbols):
            captured["symbols"] = list(symbols)
            return [
                SimpleNamespace(
                    symbol="700.HK",
                    last_done=Decimal("338.0"),
                    prev_close=Decimal("334.8"),
                    open=Decimal("340"),
                    high=Decimal("341"),
                    low=Decimal("333"),
                    timestamp=datetime(2026, 9, 24),
                    volume=100,
                    turnover=Decimal("1"),
                ),
                SimpleNamespace(
                    symbol="AAPL.US",
                    last_done=Decimal("150.0"),
                    prev_close=Decimal("150.0"),
                    open=Decimal("150"),
                    high=Decimal("150"),
                    low=Decimal("150"),
                    timestamp=datetime(2026, 9, 24),
                    volume=1,
                    turnover=Decimal("1"),
                ),
            ]

    api = SimpleNamespace(
        QuoteContext=lambda cfg: FakeCtx(),
        Language=SimpleNamespace(ZH_CN=1, ZH_HK=2, EN=3),
    )
    with _fake_sdk(api):
        with patch.object(lp, "_get_quote_ctx", return_value=FakeCtx()):
            quotes, reason = lp.get_quotes_longport(
                [parse("0700.HK"), parse("AAPL"), parse("SAP.DE")]
            )
    assert reason is None
    assert captured["symbols"] == ["700.HK", "AAPL.US"]  # SAP.DE 不可映射, 已剔除
    q = quotes["0700.HK"]
    assert q.price == pytest.approx(338.0)
    assert q.prev_close == pytest.approx(334.8)
    assert q.change_pct == pytest.approx((338.0 - 334.8) / 334.8 * 100)
    assert q.currency == "HKD"
    assert quotes["AAPL"].currency == "USD"


def test_get_quotes_longport_backfills_bvps_from_pb(monkeypatch):
    """calc_indexes(PbRatio) → price/pb 反推 BVPS 填入 Quote (长桥实时口径)."""

    class FakeCtx:
        def quote(self, symbols):
            return [
                SimpleNamespace(
                    symbol="700.HK",
                    last_done=Decimal("431.0"),
                    prev_close=Decimal("430.0"),
                )
            ]

        def calc_indexes(self, symbols, indexes):
            assert list(symbols) == ["700.HK"]
            return [SimpleNamespace(symbol="700.HK", pb_ratio="3.0")]

    with patch.object(lp, "_get_quote_ctx", return_value=FakeCtx()):
        quotes, reason = lp.get_quotes_longport([parse("0700.HK")])
    assert reason is None
    q = quotes["0700.HK"]
    assert q.price == pytest.approx(431.0)
    assert q.book_value == pytest.approx(431.0 / 3.0)


def test_get_quotes_longport_pb_failure_keeps_quotes(monkeypatch):
    """calc_indexes 失败 → book_value=None, 行情本体不受影响."""

    class FakeCtx:
        def quote(self, symbols):
            return [
                SimpleNamespace(
                    symbol="700.HK",
                    last_done=Decimal("431.0"),
                    prev_close=Decimal("430.0"),
                )
            ]

        def calc_indexes(self, symbols, indexes):
            raise RuntimeError("pb permission denied")

    with patch.object(lp, "_get_quote_ctx", return_value=FakeCtx()):
        quotes, reason = lp.get_quotes_longport([parse("0700.HK")])
    assert reason is None
    q = quotes["0700.HK"]
    assert q.price == pytest.approx(431.0)
    assert q.book_value is None


def test_pb_ratios_longport_filters_invalid_values(monkeypatch):
    """pb_ratio ≤0 / 非数值 → None (不参与反推), 正常值保留."""

    class FakeCtx:
        def calc_indexes(self, symbols, indexes):
            return [
                SimpleNamespace(symbol="700.HK", pb_ratio="3.0"),
                SimpleNamespace(symbol="AAPL.US", pb_ratio="0"),
                SimpleNamespace(symbol="BAD.US", pb_ratio=None),
            ]

    with patch.object(lp, "_get_quote_ctx", return_value=FakeCtx()):
        out = lp._pb_ratios_longport(["700.HK", "AAPL.US", "BAD.US"])
    assert out == {"700.HK": 3.0, "AAPL.US": None, "BAD.US": None}


def test_pb_ratios_longport_empty_and_error(monkeypatch):
    """空输入 → {}; ctx 异常 → {} (静默, 不抛)."""
    assert lp._pb_ratios_longport([]) == {}
    with patch.object(lp, "_get_quote_ctx", return_value=None):
        assert lp._pb_ratios_longport(["700.HK"]) == {}


def test_fetch_dividend_yields_maps_zero_and_skips_unsupported(monkeypatch):
    """TTM 股息率: 0 是有效值; B股/SG/加密/指数不进入长桥批."""

    def fake(symbols_lp, index_name, attr, cfg=None, **kwargs):
        assert index_name == "DividendRatioTtm"
        assert attr == "dividend_ratio_ttm"
        assert kwargs.get("allow_zero") is True
        return {"AAPL.US": 0.0, "700.HK": 1.23}

    monkeypatch.setattr(lp, "_calc_index_longport", fake)
    out = lp.fetch_dividend_yields(
        ["AAPL", "0700.HK", "BTC-USD", "900901.SS", "D05.SI"]
    )
    assert out == {"AAPL": 0.0, "0700.HK": 1.23}


def test_fetch_dividend_yields_chunk_failure_returns_nothing(monkeypatch):
    """整块失败 (未登录/限流) 不返回代码, 让调用方回落其它源."""
    monkeypatch.setattr(
        lp, "_calc_index_longport", lambda *a, **kw: {}
    )
    assert lp.fetch_dividend_yields(["AAPL"]) == {}


def test_market_date_uses_exchange_timezone():
    """UTC 进程里 SDK 的本地 naive 时间不能把港股日K提前一天."""
    old_tz = os.environ.get("TZ")
    try:
        os.environ["TZ"] = "UTC"
        time.tzset()
        # 港股 2026-09-24 00:00 HKT = 2026-09-23 16:00 UTC
        assert lp._market_date(
            datetime(2026, 9, 23, 16, 0), lp.Market.HK
        ) == date(2026, 9, 24)
        # 数字时间戳按 Unix 秒 (长桥文档口径)
        assert lp._market_date(1650384000, lp.Market.HK) == date(2022, 4, 20)
    finally:
        if old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old_tz
        time.tzset()
    # 已带交易所时区的 aware 值直接按该时区取日期
    assert lp._market_date(
        datetime(2026, 9, 24, tzinfo=ZoneInfo("Asia/Hong_Kong")),
        lp.Market.HK,
    ) == date(2026, 9, 24)


def test_get_history_longport_returns_sorted_df(monkeypatch):
    candles = [
        SimpleNamespace(
            timestamp=datetime(2026, 9, 23),
            open=Decimal("1"),
            high=Decimal("2"),
            low=Decimal("0.5"),
            close=Decimal("1.5"),
            volume=10,
        ),
        SimpleNamespace(
            timestamp=datetime(2026, 9, 24),
            open=Decimal("1.5"),
            high=Decimal("3"),
            low=Decimal("1"),
            close=Decimal("2"),
            volume=20,
        ),
    ]

    class FakeCtx:
        def history_candlesticks_by_date(self, symbol, period, adjust, start, end):
            assert symbol == "700.HK"
            return candles

    with patch.object(lp, "_get_quote_ctx", return_value=FakeCtx()):
        df = lp.get_history_longport(parse("0700.HK"), "2026-09-01", "2026-09-30")
    # date 列为 date 对象 (非字符串): 兼容 history 的 %Y-%m-%d 格式化
    assert [d.isoformat() for d in df["date"]] == ["2026-09-23", "2026-09-24"]  # 升序
    assert float(df["close"].iloc[-1]) == 2.0
    assert float(df["volume"].iloc[-1]) == 20


def test_get_history_longport_skips_unsupported_domains(monkeypatch):
    """crypto/B股/SG 不映射成伪长桥代码, 直接回退默认源 (不浪费配额)."""

    def boom(*a, **k):
        raise AssertionError("不应为不支持的市场发起长桥请求")

    monkeypatch.setattr(lp, "_ctx_call", boom)
    for sym in ("BTC-USD", "900901.SS", "D05.SI", "IXIC"):
        assert lp.get_history_longport(parse(sym), "2026-01-01") is None


def test_get_history_longport_unsupported_or_unavailable(monkeypatch):
    # 不支持的市场 → None (回退默认源); 连接失败 → None
    assert lp.get_history_longport(parse("SAP.DE"), "2026-01-01") is None
    with patch.object(lp, "_get_quote_ctx", return_value=None):
        assert lp.get_history_longport(parse("AAPL"), "2026-01-01") is None


# ---------------------------------------------------------------------------
# orchestration 接线
# ---------------------------------------------------------------------------


def _fake_quote(symbol: str):
    from tracker.providers.base import Quote

    return Quote(symbol, "x", 10.0, 9.0, 11.1, "USD")


def test_orchestration_longport_prefetch_used(monkeypatch):
    """use_longport=True 时前置命中, 后续源链不再取数."""
    from tracker.providers.base import Quote
    from tracker import cache as cache_mod

    def fake_lp(parsed, cfg=None):
        p = parsed[0]
        return {p.yahoo: Quote(p.yahoo, "x", 10.0, 9.0, 11.1, "USD")}, None

    monkeypatch.setattr("tracker.longport.get_quotes_longport", fake_lp)
    cache_mod.clear()
    quotes, errors, notes = orch.get_quotes(["AAPL"], use_longport=True)
    assert "AAPL" in quotes and errors == {} and notes == []
    cache_mod.clear()


def test_orchestration_longport_unavailable_note(monkeypatch):
    monkeypatch.setattr(
        "tracker.longport.get_quotes_longport",
        lambda parsed, cfg=None: ({}, "连接失败"),
    )
    # 回退链全部 mock: 测试只关心 note 与"前置失败不阻塞主链", 不联网
    monkeypatch.setattr(
        orch,
        "_yahoo_batch",
        lambda plist: {p.yahoo: _fake_quote(p.yahoo) for p in plist},
    )
    from tracker import cache as cache_mod

    cache_mod.clear()
    quotes, errors, notes = orch.get_quotes(["AAPL"], use_longport=True)
    assert any("长桥不可用" in n for n in notes)
    assert "AAPL" in quotes  # 回退默认源取数
    cache_mod.clear()


def test_orchestration_no_longport_by_default(monkeypatch):
    def _boom(*a, **k):
        raise AssertionError("不应调用 longport")

    monkeypatch.setattr("tracker.longport.get_quotes_longport", _boom)
    monkeypatch.setattr(
        orch,
        "_yahoo_batch",
        lambda plist: {p.yahoo: _fake_quote(p.yahoo) for p in plist},
    )
    from tracker import cache as cache_mod

    cache_mod.clear()
    quotes, errors, notes = orch.get_quotes(["AAPL"], use_longport=False)
    assert notes == []
    cache_mod.clear()


def test_orchestration_get_history_longport_passthrough(monkeypatch):
    df = pd.DataFrame(
        {
            "date": ["2026-09-24"],
            "open": [1.0],
            "high": [1.0],
            "low": [1.0],
            "close": [1.0],
            "volume": [1],
        }
    )
    monkeypatch.setattr("tracker.longport.get_history_longport", lambda p, s, e: df)
    out = orch.get_history("0700.HK", months=3, use_longport=True)
    assert float(out["close"].iloc[0]) == 1.0


# ---------------------------------------------------------------------------
# 持仓导入
# ---------------------------------------------------------------------------


class FakeMarket:
    def __init__(self, name):
        self._name = name

    def __str__(self):
        return f"Market.{self._name}"


def _pos(symbol, qty, cost, ccy, market):
    return SimpleNamespace(
        symbol=symbol,
        symbol_name=symbol,
        quantity=Decimal(str(qty)),
        cost_price=Decimal(str(cost)),
        currency=ccy,
        market=FakeMarket(market),
        available_quantity=Decimal(str(qty)),
        init_quantity=None,
    )


def test_positions_to_rows_mapping_and_skips():
    positions = [
        _pos("700.HK", 100, 457.53, "HKD", "HK"),
        _pos("AAPL.US", 10.5, 180.25, "USD", "US"),
        _pos("600519.SH", 200, 1700.0, "CNY", "CN"),
        _pos("9999.HK", 0, 1.0, "HKD", "HK"),  # 零仓位跳过
        _pos("XXX.DD", 10, 1.0, "USD", "US"),  # 非法形态跳过
    ]
    rows, skipped = lp.positions_to_rows(positions)
    assert len(rows) == 3 and len(skipped) == 2
    # 零仓位也要显式出现在 skipped 里 (不能静默消失)
    assert any("9999.HK" in s and "数量为 0" in s for s in skipped)
    by = {r["symbol"]: r for r in rows}
    assert by["0700.HK"]["quantity"] == 100
    assert by["0700.HK"]["avg_cost"] == pytest.approx(457.53)
    assert by["0700.HK"]["currency"] == "HKD"
    assert by["AAPL"]["quantity"] == 10.5
    assert by["600519.SS"]["type"] == "cn"


def test_collect_longport_via_importer(monkeypatch):
    monkeypatch.setattr(
        lp,
        "fetch_stock_positions",
        lambda cfg=None: [_pos("700.HK", 100, 457.5, "HKD", "HK")],
    )
    rows, skipped = importer.collect_longport()
    assert rows[0]["symbol"] == "0700.HK"
    assert rows[0]["type"] == "global"
    assert skipped == []


def test_fetch_stock_positions_wraps_sdk_errors(monkeypatch):
    class Api:
        def TradeContext(self, cfg):
            raise RuntimeError("token expired")

    with _fake_sdk(Api()):
        with patch.object(lp, "build_config", return_value=object()):
            with pytest.raises(RuntimeError, match="长桥持仓查询失败"):
                lp.fetch_stock_positions()


# ---------------------------------------------------------------------------
# OAuth 子进程入口 (tracker.longport_oauth)
# ---------------------------------------------------------------------------


def test_ctx_call_rebuilds_on_dead_connection(monkeypatch):
    """死连接: 首次调用异常 → 丢弃缓存 ctx → 重建后重试成功."""
    import tracker.longport as lp

    calls = {"n": 0}
    rebuilds = {"n": 0}

    class FakeCtx:
        def quote(self, syms):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("connection reset")

            class _Sq:
                symbol = syms[0]
                last_done = 1.0
                prev_close = 0.9

            return [_Sq()]

    lp._quote_ctx = FakeCtx()

    def fake_get(cfg=None):
        if lp._quote_ctx is None:
            rebuilds["n"] += 1
            lp._quote_ctx = FakeCtx()
        return lp._quote_ctx

    monkeypatch.setattr(lp, "_get_quote_ctx", fake_get)
    try:
        out = lp._ctx_call(lambda c, syms: c.quote(syms), ["AAPL.US"])
        assert out[0].last_done == 1.0
        assert calls["n"] == 2  # 首次失败 + 重建后重试
        assert rebuilds["n"] == 1
    finally:
        lp._quote_ctx = None


def test_longport_oauth_module_writes_error_without_client_id(tmp_path, monkeypatch):
    """占位/缺失 client_id → 子进程脚本写 error 状态并退出码 2."""
    from tracker import longport_oauth

    state_file = tmp_path / "state.json"
    monkeypatch.setattr(longport_oauth, "_STATE_PATH", state_file)
    monkeypatch.setattr(
        longport_oauth.longport,
        "load_config",
        lambda path=None: {
            "auth": "oauth",
            "client_id": "在此填入 OAuth 客户端注册返回的 client_id",
        },
    )
    # 直接调 main (不 spawn), 验证状态写入与退出码
    rc = longport_oauth.main()
    assert rc == 2
    data = json.loads(state_file.read_text(encoding="utf-8"))
    assert data["status"] == "error"
    assert "client_id" in data["message"]


def test_longport_oauth_module_success_flow(tmp_path, monkeypatch):
    """SDK mock: build 回调 → waiting 状态 + URL; from_oauth 验证 → ok."""
    from tracker import longport_oauth

    state_file = tmp_path / "state.json"
    monkeypatch.setattr(longport_oauth, "_STATE_PATH", state_file)
    monkeypatch.setattr(
        longport_oauth.longport,
        "load_config",
        lambda path=None: {
            "auth": "oauth",
            "client_id": "cid-9",
            "callback_port": 60355,
        },
    )

    class FakeBuilder:
        def __init__(self, cid, port=None):
            assert cid == "cid-9"

        def build(self, on_open):
            on_open("https://fake.authorize/url")
            return object()

    fake_api = SimpleNamespace(
        OAuthBuilder=FakeBuilder,
        Language=SimpleNamespace(ZH_CN=1, ZH_HK=2, EN=3),
        Config=SimpleNamespace(from_oauth=lambda oauth, **kw: object()),
    )
    monkeypatch.setattr(longport_oauth.longport, "_sdk", lambda: fake_api)
    monkeypatch.setattr("webbrowser.open", lambda *a, **kw: True)  # 防测试弹浏览器
    rc = longport_oauth.main()
    assert rc == 0
    data = json.loads(state_file.read_text(encoding="utf-8"))
    assert data["status"] == "ok"
    # waiting 中间态被覆盖为 ok (同文件原子替换); 单独验证 waiting 分支:
    longport_oauth._write_state({"status": "waiting", "url": "https://x"})
    data = json.loads(state_file.read_text(encoding="utf-8"))
    assert data["status"] == "waiting" and data["url"] == "https://x"


# ---------------------------------------------------------------------------
# 自选导入 (fetch_watchlist_groups / watchlist_to_rows)
# ---------------------------------------------------------------------------


def _wl_group(name, secs):
    return SimpleNamespace(name=name, securities=secs)


def _wl_sec(symbol, name="X", watched_price=None):
    return SimpleNamespace(symbol=symbol, name=name, watched_price=watched_price)


def test_watchlist_to_rows_normalizes_and_merges_groups():
    groups = [
        _wl_group("us", [_wl_sec("AAPL.US", "苹果", 250), _wl_sec("TAP.A.US")]),
        _wl_group("etf", [_wl_sec("AAPL.US", "苹果", 250)]),  # 跨组重复
        _wl_group("hk", [_wl_sec("700.HK"), _wl_sec("600519.SH")]),
        _wl_group("sg", [_wl_sec("D05.SG")]),
    ]
    rows, skipped = lp.watchlist_to_rows(groups)
    assert skipped == []
    by_sym = {r["symbol"]: r for r in rows}
    assert set(by_sym) == {"AAPL", "TAP-A", "0700.HK", "600519.SS", "D05.SI"}
    assert by_sym["AAPL"]["lists"] == ["us", "etf"]  # 跨组合并 lists
    assert by_sym["AAPL"]["note"] == "苹果 (长桥关注价 250)"
    assert by_sym["TAP-A"]["lists"] == ["us"]  # 类别股点分 → 连字符
    assert by_sym["700.HK".replace("700", "0700")]["lists"] == ["hk"]


def test_watchlist_to_rows_skips_unmappable_once():
    groups = [
        _wl_group("a", [_wl_sec("SAP.DE"), _wl_sec("BP.L")]),
        _wl_group("b", [_wl_sec("SAP.DE")]),  # 跨组重复: 原因只记一次
    ]
    rows, skipped = lp.watchlist_to_rows(groups)
    assert rows == []
    assert len(skipped) == 2  # SAP.DE ×1 + BP.L ×1
    assert all("无法映射" in s for s in skipped)


def test_watchlist_to_rows_watched_price_without_name():
    rows, _ = lp.watchlist_to_rows([_wl_group("g", [_wl_sec("AAPL.US", "", 7.5)])])
    assert rows[0]["note"] == "长桥关注价 7.5"


def test_watchlist_to_rows_migrates_renamed_symbols():
    """改码代码自动迁移到接替代码 (ERJ→EMBJ), 关注价保留."""
    rows, skipped = lp.watchlist_to_rows(
        [_wl_group("g", [_wl_sec("ERJ.US", "Embraer", 33.2)])]
    )
    assert [r["symbol"] for r in rows] == ["EMBJ"]
    assert rows[0]["note"] == "Embraer (长桥关注价 33.2)"
    assert skipped == []


def test_watchlist_to_rows_skips_delisted_without_successor():
    """已退市且无接替码 (CLDL 清盘) 跳过并说明, 不产出行."""
    rows, skipped = lp.watchlist_to_rows(
        [_wl_group("g", [_wl_sec("CLDL.US", "云2x"), _wl_sec("AAPL.US")])]
    )
    assert [r["symbol"] for r in rows] == ["AAPL"]
    assert len(skipped) == 1
    assert "已退市" in skipped[0] and "CLDL" in skipped[0]


def test_watchlist_to_rows_skips_n_prefix_placeholder():
    """长桥打新占位码 (N 前缀) 拿不到行情, 导入即跳过."""
    rows, skipped = lp.watchlist_to_rows(
        [_wl_group("g", [_wl_sec("N22117.HK", "魔方"), _wl_sec("700.HK", "腾讯")])]
    )
    assert [r["symbol"] for r in rows] == ["0700.HK"]
    assert len(skipped) == 1 and "未挂牌" in skipped[0]


def test_fetch_watchlist_groups_uses_quote_ctx(monkeypatch):
    sentinel = [_wl_group("g", [])]
    monkeypatch.setattr(
        lp, "_get_quote_ctx", lambda cfg=None: FakeWatchlistCtx(sentinel)
    )
    assert lp.fetch_watchlist_groups() is sentinel


class FakeWatchlistCtx:
    def __init__(self, groups):
        self._groups = groups

    def watchlist(self):
        return self._groups


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------


def test_settings_default_use_longport(tmp_path):
    from tracker import storage

    data = storage.load_settings(tmp_path / "missing.json")
    assert data["use_longport"] is False
    storage.save_settings({"use_longport": True}, tmp_path / "s.json")
    data = storage.load_settings(tmp_path / "s.json")
    assert data["use_longport"] is True


def test_static_names_continues_after_chunk_failure(monkeypatch):
    from tracker import longport as lp

    monkeypatch.setattr(lp, "_BATCH", 2)
    calls = {"n": 0}

    class Info:
        def __init__(self, symbol, currency):
            self.symbol = symbol
            self.currency = currency
            self.name_cn = ""
            self.name_en = ""
            self.name_hk = ""

    def fake_ctx(fn, *args, cfg=None, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("rate limited")
        return [Info("700.HK", "HKD"), Info("9070.HK", "USD")]

    monkeypatch.setattr(lp, "_ctx_call", fake_ctx)
    _names, currencies = lp.static_names_longport(
        ["700.HK", "9070.HK", "AAPL.US", "MSFT.US"]
    )
    assert calls["n"] == 2, "首块失败后必须继续处理后续块"
    assert currencies == {"700.HK": "HKD", "9070.HK": "USD"}


class TestLongportFixes:
    def test_crypto_index_filtered_from_batch(self, monkeypatch):
        """crypto/index 不映射成长桥伪代码 (整批报错会拖丢所有股票行情)."""
        captured = []

        class _Ctx:
            def quote(self, syms):
                captured.extend(syms)
                return []

        monkeypatch.setattr(
            "tracker.longport._ctx_call",
            lambda fn, *a, **kw: fn(_Ctx(), *a) if a else fn(_Ctx()),
        )
        from tracker import longport as lp

        lp.get_quotes_longport(
            [parse("AAPL"), parse("BTC-USD"), parse("IX.DXY")]
        )
        assert captured == ["AAPL.US"]

    def test_positions_to_rows_keeps_short_and_zero_cost(self):
        from tracker import longport as lp

        class Pos:
            def __init__(self, symbol, quantity, cost_price):
                self.symbol = symbol
                self.quantity = quantity
                self.cost_price = cost_price
                self.currency = "USD"

        rows, skipped = lp.positions_to_rows(
            [
                Pos("AAPL.US", -10, 100.0),  # 空头保留负数量
                Pos("MSFT.US", 5, 0),  # 0 成本是合法值, 不当缺失
                Pos("TSLA.US", 0, 50.0),  # 零数量跳过
            ]
        )
        by_sym = {r["symbol"]: r for r in rows}
        assert by_sym["AAPL"]["quantity"] == -10.0
        assert by_sym["MSFT"]["avg_cost"] == 0.0
        assert "TSLA" not in by_sym


def test_close_ctx_calls_close_and_swallows_errors():
    class _WithClose:
        closed = False

        def close(self):
            self.closed = True

    class _BadClose:
        def close(self):
            raise RuntimeError("boom")

    ctx = _WithClose()
    lp._close_ctx(ctx)
    assert ctx.closed is True
    # 旧版 SDK 无 close 或 close 抛错时不能影响主流程
    lp._close_ctx(_BadClose())
    lp._close_ctx(object())


class TestLongportPositionAndWatchlistFixes:
    def test_fetch_stock_positions_falls_back_to_us_asset_overview(self, monkeypatch):
        """美股数据中心账户 stock_positions 报区域错误 → 回退 us_asset_overview."""

        class _Ctx:
            def stock_positions(self):
                raise RuntimeError("region error: AP accounts only")

            def us_asset_overview(self):
                return SimpleNamespace(
                    stock_list=[
                        SimpleNamespace(
                            symbol="AAPL",
                            full_symbol="AAPL.US",
                            quantity="-10",
                            average_cost="150.5",
                            currency="USD",
                            position_side="SHORT",
                        ),
                        SimpleNamespace(
                            symbol="",
                            full_symbol="MSFT.US",
                            quantity="5",
                            average_cost="",
                            currency="USD",
                            position_side="LONG",
                        ),
                        SimpleNamespace(
                            symbol="TSLA",
                            full_symbol="",
                            quantity="2",
                            average_cost="200",
                            currency="USD",
                            position_side="SHORT",
                        ),
                    ]
                )

        api = SimpleNamespace(TradeContext=lambda cfg: _Ctx())
        with _fake_sdk(api):
            with patch.object(lp, "build_config", return_value=object()):
                positions = lp.fetch_stock_positions()
        by_sym = {p.symbol: p for p in positions}
        assert set(by_sym) == {"AAPL.US", "MSFT.US", "TSLA.US"}
        assert by_sym["AAPL.US"].quantity == -10
        assert by_sym["MSFT.US"].cost_price == ""
        assert by_sym["TSLA.US"].quantity == -2
        rows, skipped = lp.positions_to_rows(positions)
        by_row = {r["symbol"]: r for r in rows}
        assert by_row["AAPL"]["quantity"] == -10
        assert by_row["AAPL"]["avg_cost"] == pytest.approx(150.5)
        assert by_row["MSFT"]["avg_cost"] is None
        assert by_row["TSLA"]["quantity"] == -2
        assert skipped == []

    def test_watchlist_duplicate_group_fills_missing_note(self):
        groups = [
            _wl_group("a", [_wl_sec("700.HK", "", None)]),
            _wl_group("b", [_wl_sec("700.HK", "腾讯", 300)]),
        ]
        rows, skipped = lp.watchlist_to_rows(groups)
        assert skipped == []
        assert len(rows) == 1
        assert rows[0]["lists"] == ["a", "b"]
        assert rows[0]["note"] == "腾讯 (长桥关注价 300)"

    def test_oauth_subprocess_passes_endpoint_overrides(self, tmp_path, monkeypatch):
        from tracker import longport_oauth

        state_file = tmp_path / "state.json"
        monkeypatch.setattr(longport_oauth, "_STATE_PATH", state_file)
        cfg = {
            "auth": "oauth",
            "client_id": "cid-9",
            "callback_port": 60355,
            "language": "en",
            "http_url": "https://openapi.example.com",
            "quote_ws_url": "wss://quote.example.com",
            "trade_ws_url": "wss://trade.example.com",
        }
        monkeypatch.setattr(
            longport_oauth.longport, "load_config", lambda path=None: cfg
        )
        captured = {}

        class FakeBuilder:
            def __init__(self, cid, port=None):
                pass

            def build(self, on_open):
                on_open("https://fake.authorize/url")
                return object()

        def fake_from_oauth(oauth, **kwargs):
            captured.update(kwargs)
            return object()

        fake_api = SimpleNamespace(
            OAuthBuilder=FakeBuilder,
            Language=SimpleNamespace(ZH_CN=1, ZH_HK=2, EN=3),
            Config=SimpleNamespace(from_oauth=fake_from_oauth),
        )
        monkeypatch.setattr(longport_oauth.longport, "_sdk", lambda: fake_api)
        rc = longport_oauth.main()
        assert rc == 0
        assert captured == {
            "language": 3,
            "http_url": "https://openapi.example.com",
            "quote_ws_url": "wss://quote.example.com",
            "trade_ws_url": "wss://trade.example.com",
        }


def test_positions_to_rows_normalizes_cnh_to_cny():
    pos = _pos("600519.SH", 10, 1500.0, "CNH", "CN")
    rows, skipped = lp.positions_to_rows([pos])
    assert skipped == []
    assert rows[0]["currency"] == "CNY"


def test_positions_to_rows_cross_currency_migration_drops_old_cost():
    """长桥持仓迁移 BRFS.US → MBRF3.SA 跨币种时清空美元成本并改标 BRL."""
    rows, skipped = lp.positions_to_rows(
        [_pos("BRFS.US", 10, 5.0, "USD", "US")]
    )
    assert len(rows) == 1
    assert rows[0]["symbol"] == "MBRF3.SA"
    assert rows[0]["avg_cost"] is None
    assert rows[0]["currency"] == "BRL"
    assert any("跨币种迁移" in s and "USD→BRL" in s for s in skipped)


def test_ctx_call_hard_timeout_and_cooldown(monkeypatch):
    """SDK 阻塞调用不得无限挂起: 超时后丢弃连接并进入短冷却快速降级."""
    import threading

    gate = threading.Event()
    closed = []

    class SlowCtx:
        def quote(self, syms):
            gate.wait(2)
            return []

        def close(self):
            closed.append(True)

    lp._quote_ctx = SlowCtx()
    lp._unavailable = None
    monkeypatch.setattr(lp, "_RPC_TIMEOUT", 0.05)
    try:
        t0 = time.monotonic()
        with pytest.raises(TimeoutError):
            lp._ctx_call(lambda c, syms: c.quote(syms), ["AAPL.US"])
        assert time.monotonic() - t0 < 1.0
        assert lp._quote_ctx is None and closed
        assert "超时" in (lp.unavailable_reason() or "")

        t1 = time.monotonic()
        with pytest.raises(RuntimeError, match="超时"):
            lp._ctx_call(lambda c: c.quote(["AAPL.US"]))
        assert time.monotonic() - t1 < 0.5
    finally:
        gate.set()
        lp._quote_ctx = None
        lp._unavailable = None
