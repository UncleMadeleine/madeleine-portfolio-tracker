import json
import time
import types
from datetime import date, timedelta

import pandas as pd
import pytest

import tracker.ibkr as ibkr_mod
import tracker.prices as prices_mod
import tracker.fx as fx
from tracker.ibkr import (
    ContractSpec,
    contract_spec,
    ibkr_to_yahoo,
    load_config,
    positions_to_rows,
    quote_from_ticker,
)
from tracker.prices import Quote
from tracker.symbols import parse


class FakeTicker:
    def __init__(self, price=None, last=None, close=None, currency="USD"):
        self._price = price
        self.last = last
        self.close = close
        self.contract = types.SimpleNamespace(currency=currency)

    def marketPrice(self):
        return self._price


class FakeContract:
    def __init__(self, symbol, exchange, currency, primaryExchange="", secType="STK"):
        self.symbol = symbol
        self.exchange = exchange
        self.currency = currency
        self.primaryExchange = primaryExchange
        self.secType = secType


class FakePosition:
    def __init__(self, contract, position, avgCost):
        self.contract = contract
        self.position = position
        self.avgCost = avgCost


def test_load_config_merge(tmp_path):
    f = tmp_path / "ibkr.json"
    f.write_text(
        json.dumps({"port": 9999, "exchanges": {"CN": "SHSE"}}), encoding="utf-8"
    )
    cfg = load_config(f)
    assert cfg["port"] == 9999
    assert cfg["host"] == "127.0.0.1"
    assert cfg["exchanges"]["CN"] == "SHSE"
    assert cfg["exchanges"]["US"] == "SMART"


def test_load_config_filters_comment_keys(tmp_path):
    f = tmp_path / "ibkr.json"
    f.write_text(json.dumps({"_comment": "note", "port": 1234}), encoding="utf-8")
    cfg = load_config(f)
    assert "_comment" not in cfg
    assert cfg["port"] == 1234


def test_load_config_env_override(tmp_path, monkeypatch):
    f = tmp_path / "custom.json"
    f.write_text(json.dumps({"port": 7777, "client_id": 99}), encoding="utf-8")
    monkeypatch.setenv("IBKR_CONFIG", str(f))
    cfg = load_config()
    assert cfg["port"] == 7777
    assert cfg["client_id"] == 99
    # 模板/兜底值继承
    assert cfg["host"] == "127.0.0.1"
    assert cfg["exchanges"]["US"] == "SMART"


def test_load_config_falls_back_to_example(tmp_path, monkeypatch):
    # 无真实配置且无 env 时, 回退到包内模板 tracker/templates/ibkr.example.json
    monkeypatch.setattr(ibkr_mod, "DEFAULT_CONFIG", tmp_path / "nope.json")
    monkeypatch.delenv("IBKR_CONFIG", raising=False)
    monkeypatch.delenv("IBKR_MODE", raising=False)
    cfg = load_config()
    assert cfg["host"] == "127.0.0.1"
    assert cfg["mode"] == "paper"
    # 键名与 contract_spec 实际读取的一致 (旧的 "CN" 是死键, 已从模板移除)
    assert cfg["exchanges"]["CN_SH"] == "SEHKNTL"
    assert cfg["exchanges"]["HK"] == "SEHK"


def test_mode_port_resolution(tmp_path, monkeypatch):
    # mode=paper -> 4002, mode=live -> 4001; 显式 port 优先于 mode
    monkeypatch.delenv("IBKR_MODE", raising=False)
    f = tmp_path / "ibkr.json"
    f.write_text(json.dumps({"mode": "live"}), encoding="utf-8")
    cfg = load_config(f)
    assert ibkr_mod._mode_port(cfg) == 4001
    f.write_text(json.dumps({"mode": "paper"}), encoding="utf-8")
    assert ibkr_mod._mode_port(load_config(f)) == 4002
    f.write_text(json.dumps({"mode": "live", "port": 7497}), encoding="utf-8")
    assert ibkr_mod._mode_port(load_config(f)) == 7497


def test_mode_env_overrides_file(tmp_path, monkeypatch):
    f = tmp_path / "ibkr.json"
    f.write_text(json.dumps({"mode": "paper"}), encoding="utf-8")
    monkeypatch.setenv("IBKR_MODE", "LIVE")
    cfg = load_config(f)
    assert cfg["mode"] == "live"
    assert ibkr_mod._mode_port(cfg) == 4001


def test_unknown_mode_reports_error(monkeypatch):
    # 非法 mode 不抛异常, 记录不可用原因供上层展示
    monkeypatch.setattr(ibkr_mod, "_client", None)
    monkeypatch.setattr(ibkr_mod, "_unavailable", None)
    ib = ibkr_mod._get_client(
        {
            "host": "127.0.0.1",
            "mode": "bogus",
            "client_id": 1,
            "connect_timeout": 1,
            "market_data_type": 3,
        }
    )
    assert ib is None
    assert ibkr_mod._unavailable is not None
    assert "未知 mode" in ibkr_mod._unavailable[0]


def test_contract_spec_all_markets():
    cases = [
        ("AAPL", ContractSpec("AAPL", "SMART", "USD")),
        # 美股类别股: Yahoo 连字符 → IBKR 合约库空格形态
        ("BRK-B", ContractSpec("BRK B", "SMART", "USD")),
        # A股: 沪深港通通道 (沪=SEHKNTL, 深=SEHKSZSE), CNH 计价, 无 tradingClass
        ("600519.SS", ContractSpec("600519", "SEHKNTL", "CNH")),
        ("688981.SS", ContractSpec("688981", "SEHKSTAR", "CNH")),
        ("000001.SZ", ContractSpec("000001", "SEHKSZSE", "CNH")),
        ("002594.SZ", ContractSpec("002594", "SEHKSZSE", "CNH")),
        ("900902.SS", ContractSpec("900902", "SHSE", "USD", "900902")),
        ("200012.SZ", ContractSpec("200012", "SZSE", "HKD", "200012")),
        # 港股多柜台: currency 留空由 IBKR 按代码补全 (HKD 主柜台 / RMB 柜台 8xxxx
        # → CNH / USD 柜台 9xxx → USD 代码上无法区分, 硬编码 HKD 会让后两者查无合约)
        ("0700.HK", ContractSpec("700", "SEHK", "")),
        ("82318.HK", ContractSpec("82318", "SEHK", "")),
        ("9804.HK", ContractSpec("9804", "SEHK", "")),
        ("SAP.DE", ContractSpec("SAP", "IBIS", "EUR")),
        # 荷兰 Euronext 阿姆斯特丹: IBKR 交易所代号 AEB, 合约 symbol 与 Yahoo 一致
        ("PRX.AS", ContractSpec("PRX", "AEB", "EUR")),
        ("ASML.AS", ContractSpec("ASML", "AEB", "EUR")),
        ("BP.L", ContractSpec("BP.", "LSE", "GBP")),
        ("LSEG.L", ContractSpec("LSEG.", "LSE", "GBP")),
        # LSE 国际挂盘 (IOB): IBKR 实际交易所代号 LSEIOB1; .IL symbol 不带
        # 尾点, 币种混杂 (KAP=USD) 故留空
        ("KAP.IL", ContractSpec("KAP", "LSEIOB1", "")),
        ("RY.TO", ContractSpec("RY", "TSE", "CAD")),
        ("X.V", ContractSpec("X", "VENTURE", "CAD")),
        ("ABC.CN", ContractSpec("ABC", "CSE", "CAD")),
        ("DEF.NE", ContractSpec("DEF", "NEOE", "CAD")),
        ("BHP.AX", ContractSpec("BHP", "ASX", "AUD")),
        # SGX 有 SGD (D05 星展) 与 USD (D01/NIO) 计价证券: currency 留空由 IBKR 补全
        ("D05.SI", ContractSpec("D05", "SGX", "")),
        ("NIO.SI", ContractSpec("NIO", "SGX", "")),
        # B3 现行交易所代号 (旧 BVMF 已下线)
        ("MBRF3.SA", ContractSpec("MBRF3", "B3", "BRL")),
        # 日股: 东京 TSEJ, JPY 计价, 合约 symbol 与 Yahoo 同为 4 位数字
        ("9984.T", ContractSpec("9984", "TSEJ", "JPY")),
        # 韩股: KOSPI=KRX (.KS) / KOSDAQ=KOSDAQ (.KQ), KRW 计价, 6 位带前导零
        ("005930.KS", ContractSpec("005930", "KRX", "KRW")),
        ("005935.KS", ContractSpec("005935", "KRX", "KRW")),
        ("035720.KQ", ContractSpec("035720", "KOSDAQ", "KRW")),
    ]
    for sym, expected in cases:
        assert contract_spec(parse(sym)) == expected, sym


def test_contract_spec_exchange_override():
    spec = contract_spec(parse("600519.SS"), exchanges={"CN_SH": "SEHKNTL2"})
    assert spec == ContractSpec("600519", "SEHKNTL2", "CNH")


def test_contract_spec_ca_cse_neo_override():
    """CA_CN / CA_NE 可用配置覆写 (与 CA_V 同一惯例)."""
    spec = contract_spec(parse("ABC.CN"), exchanges={"CA_CN": "CSE"})
    assert spec == ContractSpec("ABC", "CSE", "CAD")
    spec = contract_spec(parse("DEF.NE"), exchanges={"CA_NE": "NEOE"})
    assert spec == ContractSpec("DEF", "NEOE", "CAD")


def test_quote_from_ticker_normal():
    q = quote_from_ticker("AAPL", FakeTicker(price=150.0, close=100.0))
    assert q.price == 150.0
    assert q.prev_close == 100.0
    assert q.change_pct == 50.0
    assert q.currency == "USD"


def test_quote_from_ticker_gbx_pence():
    q = quote_from_ticker("BP.L", FakeTicker(price=539.7, close=528.0, currency="GBX"))
    assert q.currency == "GBP"
    assert abs(q.price - 5.397) < 1e-9
    assert abs(q.prev_close - 5.28) < 1e-9


def test_quote_from_ticker_lseg_gbp_quote_is_pence():
    """LSEG.L (伦交所集团): contract_spec 请求 GBP 柜台, IBKR 以便士报价、
    currency 仍报 GBP —— 按市场判定 ÷100 (8768p = £87.68), 不能按币种字面放过。
    """
    q = quote_from_ticker(
        "LSEG.L", FakeTicker(price=8768.0, close=8684.0, currency="GBP")
    )
    assert q.currency == "GBP"
    assert abs(q.price - 87.68) < 1e-9
    assert abs(q.prev_close - 86.84) < 1e-9


def test_positions_to_rows_lse_avg_cost_pence_to_pounds():
    """回归: LSE 主板英股 avgCost 与行情同为便士口径, 必须 ÷100 折成英镑.

    IBKR 对英镑柜台以便士报价而 contract.currency 报 GBP (见 _is_pence_quote),
    avgCost 是同单位的每股价格字段。项目规范 avg_cost 按英镑计 (README/模板
    _说明), 不折算会把成本放大 100 倍 (LSEG.L 成本 £8768 vs 市价 £87.68,
    盈亏率错到 -99%)。IOB (.IL) 币种由 IBKR 自报, 按面值不折算。
    """
    positions = [
        # LSE 主板: 合约币种 GBP, 价/成本均为便士 (8768p = £87.68)
        FakePosition(FakeContract("LSEG", "LSE", "GBP"), 20.0, 8768.0),
        # LSE 显式报 GBX (便士符号) 同样折算
        FakePosition(FakeContract("BP", "LSE", "GBX"), 100.0, 539.7),
        # LSE 国际挂盘: IBKR 自报 USD, 成本按面值 (KAP.IL $64.4)
        FakePosition(FakeContract("KAP", "IOB", "USD"), 31.0, 64.4),
        # LSE 上市的美元计价 ETF (HEAL.L): 自报 USD, 按面值
        FakePosition(FakeContract("HEAL", "LSEETF", "USD"), 50.0, 10.935),
        # 非英股不受影响
        FakePosition(FakeContract("AAPL", "SMART", "USD"), 10.0, 150.0),
    ]
    rows, skipped = positions_to_rows(positions)
    assert skipped == []
    by_sym = {r["symbol"]: r for r in rows}
    assert by_sym["LSEG.L"]["avg_cost"] == pytest.approx(87.68)
    assert by_sym["BP.L"]["avg_cost"] == pytest.approx(5.397)
    assert by_sym["KAP.IL"]["avg_cost"] == 64.4
    assert by_sym["HEAL.L"]["avg_cost"] == 10.935
    assert by_sym["AAPL"]["avg_cost"] == 150.0


def test_quote_from_ticker_iob_usd_not_scaled():
    """回归: .IL (LSE 国际挂盘) 币种由 IBKR 自报 (KAP.IL=USD 64.4)。

    此前把 .IL 也当便士市场, KAP.IL 被折成 0.644 GBP (跌 99%); yfinance 路径
    一直正确, 仅 IBKR 路径有此错。contract_spec 对 IOB 请求空币种, IBKR 返回的
    就是真实交易币种 (KAP=USD, 亦有 GBP/EUR 计价线), 不能按市场一律 ÷100。
    """
    q = quote_from_ticker("KAP.IL", FakeTicker(price=64.4, close=63.2, currency="USD"))
    assert q.currency == "USD"
    assert q.price == 64.4
    assert q.prev_close == 63.2


def test_quote_from_ticker_lse_usd_quoted_not_scaled():
    """回归: LSE 主板线若 IBKR 自报 USD (如美元计价的 LSE ETF HEAL.L), 按面值。

    contract_spec 对英股请求 GBP 柜台, 正常路径 IBKR 回报 GBP (便士口径);
    自报其他币种时以币种为准, 不能再 ÷100 (此前 .L 一律 ÷100, 会把
    HEAL.L 的 $10.935 折成 $0.109)。
    """
    q = quote_from_ticker(
        "HEAL.L", FakeTicker(price=10.935, close=10.915, currency="USD")
    )
    assert q.currency == "USD"
    assert q.price == 10.935
    assert q.prev_close == 10.915


def test_quote_from_ticker_no_data():
    assert quote_from_ticker("X", FakeTicker(price=float("nan"))) is None
    assert quote_from_ticker("X", FakeTicker(price=None, last=None, close=None)) is None


def test_quote_from_ticker_cnh_normalized_to_cny():
    # 港股人民币柜台经 IBKR 报 CNH: 统一折算为项目口径 CNY (否则汇率层 missing)
    q = quote_from_ticker(
        "82318.HK", FakeTicker(price=42.64, close=43.0, currency="CNH")
    )
    assert q.currency == "CNY"
    assert q.price == 42.64


def test_quote_from_ticker_fallback_to_last_and_close():
    q = quote_from_ticker("X", FakeTicker(price=float("nan"), last=155.0, close=150.0))
    assert q.price == 155.0
    q2 = quote_from_ticker("X", FakeTicker(price=float("nan"), last=None, close=120.0))
    assert q2.price == 120.0


def test_ibkr_to_yahoo_mappings():
    cases = [
        (("700", "SEHK", "", "HKD"), "0700.HK"),
        (("0005", "SEHK", "", "HKD"), "0005.HK"),
        # 港股人民币柜台 (82318 中国平安-R): SEHK + CNY + 5位8开头,
        # 必须按交易所归位 .HK, 不能落进 8 开头北交所前缀误判 82318.BJ
        (("82318", "SEHK", "", "CNY"), "82318.HK"),
        (("80737", "SEHK", "", "CNY"), "80737.HK"),
        (("600519", "SEHK", "", "CNY"), "600519.SS"),
        (("000001", "SEHK", "", "CNY"), "000001.SZ"),
        (("688981", "SEHK", "", "CNY"), "688981.SS"),
        (("900902", "SHSE", "", "USD"), "900902.SS"),
        (("920100", "SEHK", "", "CNY"), "920100.BJ"),
        (("X", "TSXV", "", "CAD"), "X.V"),
        (("ABC", "CSE", "", "CAD"), "ABC.CN"),
        (("ABC", "CXI", "", "CAD"), "ABC.CN"),
        (("DEF", "NEOEX", "", "CAD"), "DEF.NE"),
        # NEOE = Cboe Canada 现行代号; 缺失会让同步回来的代码被改写成 .TO
        (("DEF", "NEOE", "", "CAD"), "DEF.NE"),
        (("430047", "SEHK", "", "CNY"), "430047.BJ"),
        (("200012", "SZSE", "", "HKD"), "200012.SZ"),
        (("SAP", "IBIS", "", "EUR"), "SAP.DE"),
        (("SAP", "FWB", "", "EUR"), "SAP.DE"),
        # 荷兰 Euronext 阿姆斯特丹: AEB (primaryExchange) / AMS / XAMS → .AS
        (("PRX", "AEB", "", "EUR"), "PRX.AS"),
        (("PRX", "SMART", "AEB", "EUR"), "PRX.AS"),
        (("ASML", "XAMS", "", "EUR"), "ASML.AS"),
        (("BP", "LSE", "", "GBX"), "BP.L"),
        (("LSEG", "LSE", "", "GBP"), "LSEG.L"),
        # LSE 合约 symbol 带尾点 (contract_spec 产出 "LSEG."): 不剥掉会拼出 LSEG..L
        (("LSEG.", "LSE", "", "GBP"), "LSEG.L"),
        (("RY", "TSE", "", "CAD"), "RY.TO"),
        (("X", "TSXV", "", "CAD"), "X.V"),
        (("X", "VENTURE", "", "CAD"), "X.V"),
        (("ABC", "CSE", "", "CAD"), "ABC.CN"),
        (("DEF", "NEOEX", "", "CAD"), "DEF.NE"),
        (("BHP", "ASX", "", "AUD"), "BHP.AX"),
        (("BRK B", "SMART", "", "USD"), "BRK-B"),
        (("AAPL", "SMART", "", "USD"), "AAPL"),
        (("AAPL", "", "NASDAQ", "USD"), "AAPL"),
        # 港股美元柜台 (9804.HK PP越南-U): SEHK + USD 归 .HK, 不能落进美股分支
        (("9804", "SEHK", "", "USD"), "9804.HK"),
        # SGX USD 计价证券 (D01/NIO): SGX + USD 仍归 .SI (IBKR 报 USD 币种)
        (("D01", "SGX", "", "USD"), "D01.SI"),
        # B3 现行交易所代号
        (("MBRF3", "B3", "", "BRL"), "MBRF3.SA"),
        # 日股: TSEJ (东京) → .T; JPY 兜底覆盖 SMART 路由 (真实交易所只在
        # primaryExchange 上); 裸 "TSE" 是多伦多, 不在东京别名里
        (("9984", "TSEJ", "", "JPY"), "9984.T"),
        (("8830", "TSEJ", "TSEJ", "JPY"), "8830.T"),
        (("9984", "SMART", "TSEJ", "JPY"), "9984.T"),
        (("9984", "XJPX", "", "JPY"), "9984.T"),
        # 韩股: KOSDAQ 分支前置 (KRX/KSE 是 KOSPI 口径), KRW 兜底归 .KS
        (("005930", "KRX", "", "KRW"), "005930.KS"),
        (("005935", "SMART", "KRX", "KRW"), "005935.KS"),
        (("035720", "KOSDAQ", "", "KRW"), "035720.KQ"),
        (("035720", "XKOS", "", "KRW"), "035720.KQ"),
        # LSE 国际挂盘 (IOB): Kazatomprom GDR (KAP.IL, IOB/USD)。落进 USD 兜底
        # 会拼出裸 KAP 被当成美股, 而该代码在美股已退市 (KapStone) → 无行情
        (("KAP", "IOB", "", "USD"), "KAP.IL"),
        (("KAP", "LSEIOB1", "", "USD"), "KAP.IL"),
        (("KAP", "LSEIOB1", "LSEIOB1", "USD"), "KAP.IL"),
        (("KAP", "IOB", "IOB", "USD"), "KAP.IL"),
        # SMART 路由的 IOB 合约: 真实交易所只在 primaryExchange 上
        (("KAP", "SMART", "IOB", "USD"), "KAP.IL"),
        (("KAP", "SMART", "LSEIOB1", "USD"), "KAP.IL"),
        (("KAP", "IOB", "IOB", "GBP"), "KAP.IL"),
        (("ZZZ", "FOO", "", "ZZZ"), None),
    ]
    for args, expected in cases:
        assert ibkr_to_yahoo(*args) == expected, args


def test_positions_to_rows():
    positions = [
        FakePosition(FakeContract("AAPL", "SMART", "USD"), 10.0, 150.0),
        FakePosition(FakeContract("700", "SEHK", "HKD"), 100.0, 330.0),
        FakePosition(FakeContract("600519", "SEHK", "CNY"), 5.0, 1400.0),
        FakePosition(FakeContract("900902", "SHSE", "USD"), 200.0, 12.5),
        FakePosition(FakeContract("200012", "SZSE", "HKD"), 300.0, 8.3),
        # LSE 国际挂盘 GDR (Kazatomprom): IOB + USD → .IL, 不能落成裸 KAP (美股死代码)
        FakePosition(FakeContract("KAP", "IOB", "USD"), 31.0, 63.86),
        FakePosition(FakeContract("WEIRD", "XX", "YY"), 1.0, 1.0),
        FakePosition(FakeContract("GONE", "SMART", "USD"), 0.0, 10.0),
    ]
    rows, skipped = positions_to_rows(positions)
    assert rows == [
        {"symbol": "AAPL", "type": "global", "quantity": 10.0, "avg_cost": 150.0},
        {"symbol": "0700.HK", "type": "global", "quantity": 100.0, "avg_cost": 330.0},
        {"symbol": "600519.SS", "type": "cn", "quantity": 5.0, "avg_cost": 1400.0},
        {"symbol": "900902.SS", "type": "cn", "quantity": 200.0, "avg_cost": 12.5},
        {"symbol": "200012.SZ", "type": "cn", "quantity": 300.0, "avg_cost": 8.3},
        {"symbol": "KAP.IL", "type": "global", "quantity": 31.0, "avg_cost": 63.86},
    ]
    assert len(skipped) == 1 and "WEIRD" in skipped[0]


def _make_quote(sym, price):
    return Quote(
        symbol=sym,
        name=sym,
        price=price,
        prev_close=price,
        change_pct=0.0,
        currency="USD",
    )


def test_get_quotes_ibkr_first_then_fallback(monkeypatch):
    import tracker.providers.orchestration as orch

    ibkr_result = {"AAPL": _make_quote("AAPL", 333.0)}

    def fake_ibkr(parsed, cfg=None):
        return dict(ibkr_result), None

    def fake_batch(parsed):
        return {p.yahoo: _make_quote(p.yahoo, 1.0) for p in parsed}

    monkeypatch.setattr(ibkr_mod, "get_quotes_ibkr", fake_ibkr)
    monkeypatch.setattr(orch, "_yahoo_batch", fake_batch)
    # 清空缓存避免干扰
    monkeypatch.setattr(orch.cache_mod, "get_cached", lambda syms, ttl=300: {})
    monkeypatch.setattr(orch.cache_mod, "set_cached", lambda q: None)

    quotes, errors, notes = orch.get_quotes(["AAPL", "NVDA"], use_ibkr=True)
    assert quotes["AAPL"].price == 333.0
    assert quotes["NVDA"].price == 1.0
    assert errors == {} and notes == []


def test_get_quotes_ibkr_unavailable_note(monkeypatch):
    import tracker.providers.orchestration as orch

    def fake_ibkr(parsed, cfg=None):
        return {}, "ConnectionRefusedError: 拒绝"

    def fake_batch(parsed):
        return {p.yahoo: _make_quote(p.yahoo, 2.0) for p in parsed}

    monkeypatch.setattr(ibkr_mod, "get_quotes_ibkr", fake_ibkr)
    monkeypatch.setattr(orch, "_yahoo_batch", fake_batch)
    monkeypatch.setattr(orch.cache_mod, "get_cached", lambda syms, ttl=300: {})
    monkeypatch.setattr(orch.cache_mod, "set_cached", lambda q: None)

    quotes, errors, notes = orch.get_quotes(["AAPL"], use_ibkr=True)
    assert quotes["AAPL"].price == 2.0
    assert len(notes) == 1 and "IBKR 不可用" in notes[0]


def test_get_quotes_ibkr_skips_cn_and_crypto():
    """分域规范: A股/北交所/B股/crypto/指数不被 IBKR 认领, 交回默认链."""
    from tracker.symbols import parse

    assert ibkr_mod._claims_global(parse("AAPL"))
    assert ibkr_mod._claims_global(parse("0700.HK"))
    assert ibkr_mod._claims_global(parse("SAP.DE"))
    assert ibkr_mod._claims_global(parse("PRX.AS"))
    assert not ibkr_mod._claims_global(parse("600519.SS"))
    assert not ibkr_mod._claims_global(parse("000001.SZ"))
    assert not ibkr_mod._claims_global(parse("830799.BJ"))
    assert not ibkr_mod._claims_global(parse("900902.SS"))
    assert not ibkr_mod._claims_global(parse("BTC-USD"))
    assert not ibkr_mod._claims_global(parse("IX.DXY"))


def test_skip_exchanges_filters_quotes_history_and_dividends(monkeypatch):
    """skip_exchanges 命中的交易所不建立 IBKR 连接 / 不产生未订阅错误."""
    from tracker.symbols import parse

    cfg = {
        "exchanges": {},
        "skip_exchanges": ["TSE", "venture", "LSEIOB1", "IBIS"],
    }
    assert ibkr_mod.claims_symbol(parse("CKG.V"), cfg) is False
    assert ibkr_mod.claims_symbol(parse("STGO.TO"), cfg) is False
    assert ibkr_mod.claims_symbol(parse("KAP.IL"), cfg) is False
    assert ibkr_mod.claims_symbol(parse("690D.DE"), cfg) is False
    assert ibkr_mod.claims_symbol(parse("AAPL"), cfg) is True
    assert ibkr_mod.claims_symbol(parse("600519.SS"), cfg) is False
    assert [p.yahoo for p in ibkr_mod.claimable(
        [parse("CKG.V"), parse("AAPL"), parse("690D.DE")], cfg
    )] == ["AAPL"]

    def _no_connect(cfg):
        raise AssertionError("全跳过时不应建立 IBKR 连接")

    monkeypatch.setattr(ibkr_mod, "_get_client", _no_connect)
    assert ibkr_mod.get_quotes_ibkr(
        [parse("CKG.V"), parse("STGO.TO"), parse("KAP.IL"), parse("690D.DE")],
        cfg=cfg,
    ) == ({}, None)
    assert ibkr_mod.get_history_ibkr(
        [parse("CKG.V")], months=12, cfg={"exchanges": {}, "skip_exchanges": ["VENTURE"]}
    ) == ({}, None)
    assert ibkr_mod.fetch_dividend_yields(
        ["CKG.V", "690D.DE"], cfg=cfg
    ) == {}


def test_get_quotes_ibkr_claims_only_global(monkeypatch):
    """混批 (A股+美股+crypto+港股): 真函数内过滤 — A股/crypto 不进 IBKR 批次."""
    from tracker.symbols import parse

    built: list[str] = []

    class FakeIB:
        def qualifyContracts(self, *contracts):
            return list(contracts)

        def reqTickers(self, *contracts):
            return []

    monkeypatch.setattr(ibkr_mod, "_get_client", lambda cfg: FakeIB())

    orig_spec = ibkr_mod.contract_spec

    def spy_spec(p, exchanges=None):
        built.append(p.yahoo)
        return orig_spec(p, exchanges)

    monkeypatch.setattr(ibkr_mod, "contract_spec", spy_spec)

    parsed = [parse(s) for s in ["600519.SS", "AAPL", "BTC-USD", "0700.HK"]]
    quotes, reason = ibkr_mod.get_quotes_ibkr(parsed)
    # 只认领全球域: A股/crypto 不构建合约 (skip_exchanges 过滤与分块构造可能
    # 分别调用 contract_spec, 这里只断言涉及的代码集合)
    assert set(built) == {"AAPL", "0700.HK"}
    assert quotes == {} and reason is None


class _DivTicker(FakeTicker):
    def __init__(self, price, past12, currency="USD"):
        super().__init__(price=price, currency=currency)
        self.dividends = (
            None
            if past12 is None
            else types.SimpleNamespace(past12Months=past12)
        )


class _FakeDivIB:
    def __init__(self, tickers):
        self.tickers = tickers
        self.cancelled = []

    def isConnected(self):
        return True

    def reqMktData(
        self,
        contract,
        genericTickList="",
        snapshot=False,
        regulatorySnapshot=False,
        mktDataOptions=None,
    ):
        assert genericTickList == "456"
        assert snapshot is False
        return self.tickers[contract.symbol]

    def waitOnUpdate(self, timeout=0):
        return True

    def cancelMktData(self, contract):
        self.cancelled.append(contract)


def _mock_ibkr_dividends(monkeypatch, tickers):
    fake = _FakeDivIB(tickers)
    monkeypatch.setattr(ibkr_mod, "_client", fake)
    monkeypatch.setattr(ibkr_mod, "_get_client", lambda cfg: fake)
    monkeypatch.setattr(
        ibkr_mod, "_ib_module", lambda: types.SimpleNamespace(Contract=FakeContract)
    )
    monkeypatch.setattr(
        ibkr_mod,
        "_qualify_contract_pairs",
        lambda ib, m, chunk, cfg: [
            (FakeContract(p.yahoo, "SMART", "USD"), p.yahoo) for p in chunk
        ],
    )
    return fake


def test_fetch_dividend_yields_computes_past12_over_price(monkeypatch):
    fake = _mock_ibkr_dividends(
        monkeypatch,
        {
            "AAPL": _DivTicker(200.0, 4.0),
            "MSFT": _DivTicker(100.0, 0.0),
        },
    )
    out = ibkr_mod.fetch_dividend_yields(
        ["AAPL", "MSFT", "601398.SS", "BTC-USD"]
    )
    assert out == {"AAPL": pytest.approx(2.0), "MSFT": 0.0}
    # A股/加密不进入 IBKR 请求
    assert len(fake.cancelled) == 2


def test_fetch_dividend_yields_no_tick_marks_none(monkeypatch):
    fake = _mock_ibkr_dividends(
        monkeypatch, {"AAPL": _DivTicker(200.0, None)}
    )
    monkeypatch.setattr(ibkr_mod, "_IBKR_DIV_TIMEOUT", 0.0)
    out = ibkr_mod.fetch_dividend_yields(["AAPL"])
    assert out == {"AAPL": None}
    assert len(fake.cancelled) == 1


def test_fetch_dividend_yields_unavailable_client(monkeypatch):
    monkeypatch.setattr(ibkr_mod, "_get_client", lambda cfg: None)
    assert ibkr_mod.fetch_dividend_yields(["AAPL"]) == {}


def test_fetch_dividend_yields_does_not_connect_when_disabled(monkeypatch):
    """未开启 use_ibkr 且没有现成连接时, TTM 兜底不能替用户建连."""
    monkeypatch.setattr(ibkr_mod, "_client", None)
    monkeypatch.setattr(ibkr_mod, "_ibkr_enabled", lambda: False)
    monkeypatch.setattr(
        ibkr_mod,
        "_get_client",
        lambda cfg: pytest.fail("TTM 兜底不应主动连接 IBKR"),
    )
    assert ibkr_mod.fetch_dividend_yields(["AAPL"]) == {}


def test_get_quotes_ibkr_not_used_by_default(monkeypatch):
    import tracker.providers.orchestration as orch

    def fake_ibkr(parsed, cfg=None):
        raise AssertionError("未启用 IBKR 时不应调用")

    monkeypatch.setattr(ibkr_mod, "get_quotes_ibkr", fake_ibkr)
    monkeypatch.setattr(
        orch,
        "_yahoo_batch",
        lambda parsed: {p.yahoo: _make_quote(p.yahoo, 3.0) for p in parsed},
    )
    monkeypatch.setattr(orch.cache_mod, "get_cached", lambda syms, ttl=300: {})
    monkeypatch.setattr(orch.cache_mod, "set_cached", lambda q: None)
    quotes, errors, notes = orch.get_quotes(["AAPL"])
    assert quotes["AAPL"].price == 3.0
    assert notes == []


def test_get_history_ibkr(monkeypatch):
    import pandas as pd

    ibkr_df = pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-01-02", "2024-01-03"]),
            "open": [100.0, 101.0],
            "high": [102.0, 103.0],
            "low": [99.0, 100.0],
            "close": [101.0, 102.0],
            "volume": [1000.0, 1100.0],
        }
    )

    def fake_ibkr(parsed, months, cfg=None, start_date=None, end_date=None):
        return {p.yahoo: ibkr_df for p in parsed}, None

    monkeypatch.setattr(ibkr_mod, "get_history_ibkr", fake_ibkr)
    import tracker.providers.global_stocks as global_stocks
    import tracker.providers.stock_yahoo as stock_yahoo

    def _no_yahoo(p, start_date=None, end_date=None):
        raise AssertionError("不应调用 yahoo")

    monkeypatch.setattr(global_stocks, "_yahoo_history", _no_yahoo)
    monkeypatch.setattr(stock_yahoo, "_yahoo_history", _no_yahoo)

    df = prices_mod.get_history("AAPL", months=3, use_ibkr=True)
    assert len(df) == 2
    assert float(df["close"].iloc[-1]) == 102.0


def test_get_history_ibkr_fallback(monkeypatch):
    def fake_ibkr(parsed, months, cfg=None, start_date=None, end_date=None):
        return {}, "连接失败"

    yahoo_df = pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-01-02", "2024-01-03"]),
            "open": [100.0, 101.0],
            "high": [102.0, 103.0],
            "low": [99.0, 100.0],
            "close": [101.0, 102.0],
            "volume": [1000.0, 1100.0],
        }
    )

    monkeypatch.setattr(ibkr_mod, "get_history_ibkr", fake_ibkr)
    import tracker.providers.global_stocks as global_stocks
    import tracker.providers.stock_yahoo as stock_yahoo

    def _yahoo_df(p, start_date=None, end_date=None):
        return yahoo_df

    monkeypatch.setattr(global_stocks, "_yahoo_history", _yahoo_df)
    monkeypatch.setattr(stock_yahoo, "_yahoo_history", _yahoo_df)

    df = prices_mod.get_history("AAPL", months=3, use_ibkr=True)
    assert len(df) == 2


# ---------- 历史K线分块 (IBKR 1 日K单次上限 365 D → 5 年区间分块拼) ----------


class FakeBar:
    """ib_async BarData 的最小形态: 日K 的 date 已被 wrapper 解析为 date."""

    def __init__(self, d, close):
        self.date = d
        self.open = close - 0.5
        self.high = close + 0.5
        self.low = close - 1.0
        self.close = close
        self.volume = 1000.0


class FakeHistoryIB:
    """假 IB: 按 endDateTime + durationStr 模拟 IBKR 日K窗口语义.

    - endDateTime 含当日: 返回 [end - (N-1) 天, end] 内的交易日 (工作日)
    - listed 之前无数据 (模拟上市晚于区间起点)
    - calls 记录每次请求的 (durationStr 天数, endDateTime 日期), 供断言分块
    """

    def __init__(self, listed):
        self.listed = listed
        self.calls: list[tuple[int, date]] = []

    def qualifyContracts(self, *contracts):
        return list(contracts)

    def reqHistoricalData(
        self,
        contract,
        endDateTime,
        durationStr,
        barSizeSetting,
        whatToShow,
        useRTH,
        **kw,
    ):
        days = int(str(durationStr).split()[0])
        end_d = (
            endDateTime.date()
            if hasattr(endDateTime, "date")
            else date.fromisoformat(str(endDateTime)[:10])
        )
        self.calls.append((days, end_d))
        lo = max(end_d - timedelta(days=days - 1), self.listed)
        out = []
        d = lo
        while d <= end_d:
            if d.weekday() < 5:
                out.append(FakeBar(d, 100.0))
            d += timedelta(days=1)
        return out


def _hist_app(monkeypatch, listed):
    """假 IB + 免睡眠; 返回 fake 供断言请求序列."""
    fake = FakeHistoryIB(listed)
    monkeypatch.setattr(ibkr_mod, "_get_client", lambda cfg: fake)
    monkeypatch.setattr(ibkr_mod.time, "sleep", lambda s: None)
    return fake


def test_history_60_months_chunked_within_limit(monkeypatch):
    """5 年区间: 分块请求且每块 ≤365 D, 相邻窗口首尾相接, 拼接覆盖全区间."""
    fake = _hist_app(monkeypatch, listed=date.today() - timedelta(days=365 * 20))
    data, reason = ibkr_mod.get_history_ibkr(
        [parse("AAPL")], months=60, cfg={"exchanges": {}}
    )
    assert reason is None
    assert len(fake.calls) >= 2, "60 个月 > 365 D 单次上限, 必须分块"
    assert all(d <= ibkr_mod._IBKR_MAX_HIST_DAYS for d, _ in fake.calls)
    # 从新到旧相邻窗口无重叠无空洞: 后一块 end = 前一块 start - 1 天
    for i in range(len(fake.calls) - 1):
        prev_days, prev_end = fake.calls[i]
        prev_start = prev_end - timedelta(days=prev_days - 1)
        assert fake.calls[i + 1][1] == prev_start - timedelta(days=1)
    df = data["AAPL"]
    dates = list(df["date"])
    start_d = date.today() - timedelta(days=60 * 31)  # orchestration 同口径
    assert dates == sorted(dates) and len(dates) == len(set(dates))
    assert dates[0] >= start_d and dates[-1] <= date.today()
    assert (dates[-1] - dates[0]).days >= 365 * 4, "拼接结果应覆盖约 5 年"


def test_history_short_range_single_request(monkeypatch):
    """≤365 D 区间仍单次请求 (旧行为不变, 不引入多余分块)."""
    fake = _hist_app(monkeypatch, listed=date.today() - timedelta(days=365 * 20))
    data, reason = ibkr_mod.get_history_ibkr(
        [parse("AAPL")], months=6, cfg={"exchanges": {}}
    )
    assert reason is None
    assert len(fake.calls) == 1
    assert fake.calls[0][0] <= ibkr_mod._IBKR_MAX_HIST_DAYS
    assert list(data["AAPL"]["date"])[-1] <= date.today()


def test_history_explicit_two_year_range(monkeypatch):
    """显式 2 年区间: 2 块, 边界日不重复, 全部落在 [start, end] 闭区间."""
    start, end = "2021-01-01", "2022-12-31"
    fake = _hist_app(monkeypatch, listed=date(2015, 1, 1))
    data, reason = ibkr_mod.get_history_ibkr(
        [parse("AAPL")],
        months=24,
        cfg={"exchanges": {}},
        start_date=start,
        end_date=end,
    )
    assert reason is None
    assert len(fake.calls) == 2
    dates = list(data["AAPL"]["date"])
    assert dates == sorted(dates) and len(dates) == len(set(dates))
    assert dates[0] >= date.fromisoformat(start)
    assert dates[-1] <= date.fromisoformat(end)


def test_history_empty_windows_stop_early(monkeypatch):
    """标的上市晚于区间起点: 连续空块即停 (不空磨更早窗口), 已有数据保留."""
    listed = date.today() - timedelta(days=400)  # 约 13 个月前上市
    fake = _hist_app(monkeypatch, listed=listed)
    data, _ = ibkr_mod.get_history_ibkr(
        [parse("AAPL")], months=60, cfg={"exchanges": {}}
    )
    # 60 个月 ≈ 6 窗; 上市只覆盖最近 2 窗, 之后连空 2 窗即停 → 共 4 次请求
    assert len(fake.calls) == 4
    assert list(data["AAPL"]["date"])[0] >= listed


def test_history_chunk_failure_falls_back(monkeypatch):
    """任一分块失败: 该代码整体出局 (调用方回退默认源), 不返回半截区间."""

    class FlakyIB(FakeHistoryIB):
        def reqHistoricalData(self, *a, **kw):
            if self.calls:  # 第一块 (最近窗口) 成功后, 第二块起失败
                raise TimeoutError("pacing violation")
            return super().reqHistoricalData(*a, **kw)

    fake = FlakyIB(date.today() - timedelta(days=365 * 20))
    monkeypatch.setattr(ibkr_mod, "_get_client", lambda cfg: fake)
    monkeypatch.setattr(ibkr_mod.time, "sleep", lambda s: None)
    data, reason = ibkr_mod.get_history_ibkr(
        [parse("AAPL")], months=60, cfg={"exchanges": {}}
    )
    assert data == {}
    assert reason and "AAPL" in reason and "pacing violation" in reason


def test_history_timeout_trips_cooldown(monkeypatch):
    """请求超时 (Gateway HMDS 半死): 同次调用立即收手, 冷却期内不再发请求."""

    class HangingIB(FakeHistoryIB):
        def __init__(self, listed):
            super().__init__(listed)
            self.attempts = 0

        def reqHistoricalData(self, *a, **kw):
            self.attempts += 1
            raise TimeoutError()

    fake = HangingIB(date.today() - timedelta(days=365 * 20))
    monkeypatch.setattr(ibkr_mod, "_get_client", lambda cfg: fake)
    monkeypatch.setattr(ibkr_mod.time, "sleep", lambda s: None)
    data, reason = ibkr_mod.get_history_ibkr(
        [parse("AAPL"), parse("MSFT")], months=6, cfg={"exchanges": {}}
    )
    assert data == {}
    assert reason and "AAPL" in reason and "超时" in reason
    assert fake.attempts == 1, "超时后剩余代码不应再各等一轮块超时"
    assert ibkr_mod.history_blocked()

    # 冷却期内直接返回原因, 不再建立连接/发请求
    data2, reason2 = ibkr_mod.get_history_ibkr(
        [parse("AAPL")], months=6, cfg={"exchanges": {}}
    )
    assert data2 == {} and reason2
    assert fake.attempts == 1

    ibkr_mod.reset_history_fail()
    assert ibkr_mod.history_blocked() is None


def test_get_fx_rate_ibkr(monkeypatch):
    monkeypatch.setattr(
        ibkr_mod, "get_fx_rate_ibkr", lambda src, dst, cfg=None: (7.15, None)
    )
    rate = fx.get_rate("USD", "CNY", use_ibkr=True)
    assert abs(rate - 7.15) < 1e-9


def test_get_fx_rate_ibkr_fallback(monkeypatch):
    monkeypatch.setattr(
        ibkr_mod, "get_fx_rate_ibkr", lambda src, dst, cfg=None: (None, "连接失败")
    )
    monkeypatch.setattr(fx, "_cfets_rate", lambda s, d: 7.1)
    rate = fx.get_rate("USD", "CNY", use_ibkr=True)
    assert abs(rate - 7.1) < 1e-9


class _FxEvent:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler):
        if handler in self.handlers:
            self.handlers.remove(handler)
        return self

    def emit(self, code, contract):
        for handler in list(self.handlers):
            handler(0, code, f"error {code}", contract)


class _FxContract:
    def __init__(self):
        self.symbol = ""
        self.secType = ""
        self.exchange = ""
        self.currency = ""
        self.localSymbol = ""


class _FakeFxIB:
    """按 (symbol, currency) 报价的假连接: 值为 None = qualify 成功但无行情."""

    def __init__(self, books):
        self.books = dict(books)
        self.calls = []
        self.errorEvent = _FxEvent()
        self.disconnect = lambda: None

    def qualifyContracts(self, c):
        key = (c.symbol, c.currency)
        self.calls.append(("qualify",) + key)
        if key not in self.books:
            self.errorEvent.emit(200, c)  # 与真实 Gateway 一致: 合约不存在
            return [None]
        q = _FxContract()
        q.symbol, q.currency, q.secType, q.exchange = (
            c.symbol,
            c.currency,
            "CASH",
            "IDEALPRO",
        )
        return [q]

    def reqTickers(self, c):
        key = (c.symbol, c.currency)
        self.calls.append(("tickers",) + key)
        price = self.books.get(key)
        if price is None:
            self.errorEvent.emit(10089, c)  # 未订阅外汇行情包
        return [FakeTicker(price=price)]


@pytest.fixture()
def fx_fail_cache(monkeypatch):
    """每个用例独立的失败冷却表, 避免上一个用例的状态串味."""
    monkeypatch.setattr(ibkr_mod, "_fx_fail_until", {})


def _install_fx_ib(monkeypatch, books):
    fake = _FakeFxIB(books)
    monkeypatch.setattr(ibkr_mod, "_get_client", lambda cfg: fake)
    monkeypatch.setattr(
        ibkr_mod, "_ib_module", lambda: types.SimpleNamespace(Contract=_FxContract)
    )
    return fake


def test_fx_cny_maps_to_cnh_and_uses_inverse(monkeypatch, fx_fail_cache):
    fake = _install_fx_ib(monkeypatch, {("USD", "CNH"): 7.2})
    rate, reason = ibkr_mod.get_fx_rate_ibkr("CNY", "USD")
    assert reason is None
    assert rate == pytest.approx(1 / 7.2)
    # IDEALPRO 没有 CNH.USD, 必须用 USD.CNH 的反向报价
    assert ("qualify", "CNH", "USD") in fake.calls
    assert ("tickers", "USD", "CNH") in fake.calls


def test_fx_cross_via_usd(monkeypatch, fx_fail_cache):
    _install_fx_ib(monkeypatch, {("EUR", "USD"): 1.1, ("USD", "CNH"): 7.2})
    rate, reason = ibkr_mod.get_fx_rate_ibkr("EUR", "CNY")
    assert reason is None
    assert rate == pytest.approx(1.1 * 7.2)


def test_fx_no_contract_reports_clear_reason(monkeypatch, fx_fail_cache):
    # qualify 返回 [None] 时不能再去 reqTickers(None), 更不能抛 AttributeError
    _install_fx_ib(monkeypatch, {})
    rate, reason = ibkr_mod.get_fx_rate_ibkr("CNY", "USD")
    assert rate is None
    assert "无" in reason and "CNH.USD" in reason


def test_fx_failure_cooldown_skips_repeated_requests(monkeypatch, fx_fail_cache):
    fake = _install_fx_ib(monkeypatch, {("USD", "CNH"): None})
    rate, reason = ibkr_mod.get_fx_rate_ibkr("CNY", "USD")
    assert rate is None and "未订阅" in reason
    calls = len(fake.calls)
    # 冷却期内直接返回上次原因, 不再打 Gateway (未订阅时每对要白等数秒)
    assert ibkr_mod.get_fx_rate_ibkr("CNY", "USD") == (rate, reason)
    assert len(fake.calls) == calls
    # reset 后允许立即重试 (用户可能刚订阅)
    ibkr_mod.reset()
    assert ibkr_mod.get_fx_rate_ibkr("CNY", "USD")[0] is None
    assert len(fake.calls) > calls


def test_ibkr_to_yahoo_b_shares_without_exchange():
    # SMART + 空 primaryExchange 是 IBKR 常见返回; B 股必须靠代码形态识别,
    # 否则沪 B 会被当成美股裸代码、深 B 会被当成港股
    assert ibkr_to_yahoo("900902", "SMART", "", "USD") == "900902.SS"
    assert ibkr_to_yahoo("200012", "SMART", "", "HKD") == "200012.SZ"
    # 六位数字但非 B 股形态的 USD/HKD 合约不受影响 (如美股代码不会误判)
    assert ibkr_to_yahoo("AAPL", "SMART", "", "USD") == "AAPL"


def test_quote_from_ticker_pence_case_insensitive():
    # 便士符号大小写混用时都必须换算为英镑 (÷100), 否则价格放大 100 倍
    for ccy in ("GBp", "GBX", "gbx", "gbX", "gBp"):
        q = quote_from_ticker(
            "BP.L", FakeTicker(price=539.7, close=528.0, currency=ccy)
        )
        assert q.currency == "GBP", ccy
        assert abs(q.price - 5.397) < 1e-9, ccy
        assert abs(q.prev_close - 5.28) < 1e-9, ccy
    # 精确 GBP 已是英镑, 不能再除 100
    q_gbp = quote_from_ticker("X", FakeTicker(price=5.397, close=5.28, currency="GBP"))
    assert q_gbp.price == 5.397


def test_run_sync_json_writes_portfolio(tmp_path, capsys, monkeypatch):
    # --json 非 dry-run 模式必须实际写入 portfolio 文件
    import tracker.ibkr_sync as sync_mod

    positions = [
        FakePosition(FakeContract("AAPL", "SMART", "USD"), 10.0, 150.0),
    ]
    monkeypatch.setattr(ibkr_mod, "fetch_positions", lambda cfg: positions)
    monkeypatch.setattr(ibkr_mod, "load_config", lambda: {})
    p = tmp_path / "p.json"
    p.write_text(json.dumps({"base_currency": "USD", "holdings": []}), encoding="utf-8")
    sync_mod.run_sync(types.SimpleNamespace(dry_run=False, json=True, portfolio=str(p)))
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["written"] is True
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["base_currency"] == "USD"
    assert data["holdings"][0]["symbol"] == "AAPL"


def test_run_sync_json_dry_run_no_write(tmp_path, capsys, monkeypatch):
    import tracker.ibkr_sync as sync_mod

    positions = [
        FakePosition(FakeContract("AAPL", "SMART", "USD"), 10.0, 150.0),
    ]
    monkeypatch.setattr(ibkr_mod, "fetch_positions", lambda cfg: positions)
    monkeypatch.setattr(ibkr_mod, "load_config", lambda: {})
    p = tmp_path / "p.json"
    sync_mod.run_sync(types.SimpleNamespace(dry_run=True, json=True, portfolio=str(p)))
    payload = json.loads(capsys.readouterr().out)
    assert payload["written"] is False
    assert not p.exists()


class TestIbkrBatchChunking:
    """IBKR 批量分块 + 空批早停 + 连接排障提示 (离线, mock).

    回归背景: get_quotes_ibkr 曾把全部认领合约 (自选 600+ 时约 675 个)
    一次性发给 qualifyContracts/reqTickers — IBKR 账户并发行情线限额
    (典型 100) 内超量的请求被静默忽略, ib_async 的 gather 无超时
    (RequestTimeout 默认 0) 永远等不到 future → 整页挂死; 未订阅合约
    则让 gather 抛错、整批结果全丢。修复: 分块 + 块间退让 + 空批早停。
    """

    @staticmethod
    def _syms(n: int) -> list[str]:
        return [f"S{i:03d}" for i in range(n)]

    @staticmethod
    def _ticker_with_price(c):
        """带价格的假 ticker; contract 即请求的合约对象 (reqTickers 真实行为:
        ticker.contract 就是传入的合约, 代码按 id() 匹配回 symbol)."""
        t = FakeTicker(price=10.0, close=9.0, currency="USD")
        t.contract = c
        return t

    def _fake_ib(self, monkeypatch, ticker_for=None, fail_chunks=()):
        """假 IB: qualify 原样返回; reqTickers 按块记录, 可按脚本抛错/返回."""
        calls = {"qualify": [], "tickers": []}

        class FakeIB:
            RequestTimeout = 0

            def qualifyContracts(self, *contracts):
                calls["qualify"].append(len(contracts))
                return list(contracts)

            def reqTickers(self, *contracts):
                idx = len(calls["tickers"])
                calls["tickers"].append(len(contracts))
                if idx in fail_chunks:
                    raise TimeoutError("chunk timed out")
                if ticker_for is None:
                    return []
                return [ticker_for(c) for c in contracts]

        monkeypatch.setattr(ibkr_mod, "_get_client", lambda cfg: FakeIB())
        monkeypatch.setattr(ibkr_mod.time, "sleep", lambda s: None)
        return calls

    def test_reqtickers_chunked_under_limit(self, monkeypatch):
        """核心回归: 120 合约必须分块请求, 单块不超过 _IBKR_CHUNK."""
        calls = self._fake_ib(
            monkeypatch,
            ticker_for=self._ticker_with_price,
        )
        quotes, reason = ibkr_mod.get_quotes_ibkr([parse(s) for s in self._syms(120)])
        assert reason is None
        assert len(calls["tickers"]) > 1, "不得把全部合约塞进单个 reqTickers"
        assert all(n <= ibkr_mod._IBKR_CHUNK for n in calls["tickers"])
        assert len(quotes) == 120

    def test_empty_chunks_stop_early(self, monkeypatch):
        """连续空块 (无订阅/无价格): 达到上限即停, 不磨剩余块."""
        calls = self._fake_ib(monkeypatch, ticker_for=lambda c: FakeTicker())
        quotes, _ = ibkr_mod.get_quotes_ibkr([parse(s) for s in self._syms(300)])
        assert quotes == {}
        assert len(calls["tickers"]) == ibkr_mod._IBKR_EMPTY_GIVEUP

    def test_chunk_failure_keeps_other_chunks(self, monkeypatch):
        """单块失败 (超时/IBKR 报错) 不丢其余块的结果 (旧代码整批全丢)."""
        calls = self._fake_ib(
            monkeypatch,
            ticker_for=self._ticker_with_price,
            fail_chunks=(1,),
        )
        # 250 合约 = 3 块 (100+100+50), 第 2 块失败 → 第 1/3 块仍拿到行情
        quotes, _ = ibkr_mod.get_quotes_ibkr([parse(s) for s in self._syms(250)])
        assert len(calls["tickers"]) == 3
        assert len(quotes) == 150

    def test_wasted_budget_stops_early(self, monkeypatch):
        """空块累计耗时超预算: 未达连空上限也停 (混合列表里及时收手)."""
        monkeypatch.setattr(ibkr_mod, "_IBKR_WASTED_BUDGET", -1.0)
        calls = self._fake_ib(
            monkeypatch,
            ticker_for=self._ticker_with_price,
            fail_chunks=(1,),
        )
        # 块1 有数据 (wasted 清零), 块2 空 (wasted>预算) → 停, 不等连空=2
        quotes, _ = ibkr_mod.get_quotes_ibkr([parse(s) for s in self._syms(250)])
        assert len(calls["tickers"]) == 2, "空块超预算应在第 2 块后停"
        assert len(quotes) == 100

    def test_conn_fail_reason_includes_port_hint(self):
        """连接被拒: 提示附带 Gateway 运行检查与 mode→端口对照."""
        err = ConnectionRefusedError(
            "[Errno 111] Connect call failed ('127.0.0.1', 4001)"
        )
        reason = ibkr_mod._conn_fail_reason(err, {"mode": "live"})
        assert "4001" in reason and "Gateway" in reason and "4002" in reason

    def test_conn_fail_reason_plain_error_no_hint(self):
        """非连接类错误不附加排障提示 (避免误导)."""
        reason = ibkr_mod._conn_fail_reason(ValueError("boom"), {"mode": "paper"})
        assert reason == "ValueError: boom"

    @pytest.fixture(autouse=True)
    def _clear_no_data(self):
        """每个用例前后清空「零行情」负缓存, 避免相互污染."""
        ibkr_mod._no_data_until = 0.0
        yield
        ibkr_mod._no_data_until = 0.0

    def test_no_data_negative_cache_skips_next_call(self, monkeypatch):
        """全批零行情 (无订阅): 负缓存生效, 下次调用直接跳过不再请求."""
        calls = self._fake_ib(monkeypatch, ticker_for=lambda c: FakeTicker())
        q1, r1 = ibkr_mod.get_quotes_ibkr([parse(s) for s in self._syms(100)])
        assert q1 == {} and r1 is None
        n1 = len(calls["tickers"])
        q2, r2 = ibkr_mod.get_quotes_ibkr([parse(s) for s in self._syms(100)])
        assert q2 == {} and "稍后自动重试" in r2
        assert len(calls["tickers"]) == n1, "TTL 内负缓存命中不得再请求 Gateway"

    def test_partial_data_no_negative_cache(self, monkeypatch):
        """有部分行情 (混合订阅) 不进负缓存: 下次仍走 IBKR 补数."""
        self._fake_ib(monkeypatch, ticker_for=self._ticker_with_price)
        q1, _ = ibkr_mod.get_quotes_ibkr([parse(s) for s in self._syms(100)])
        assert len(q1) == 100
        q2, r2 = ibkr_mod.get_quotes_ibkr([parse(s) for s in self._syms(100)])
        assert len(q2) == 100 and r2 is None


class TestIbkrSyncDefaultAppend:
    """tracker sync 缺省改为追加合并 (旧缺省覆盖会静默丢掉其它来源持仓)。"""

    def _args(self, **kw):
        import types

        base = dict(
            portfolio=None, dry_run=False, json=True, mode=None,
            append=False, overwrite=False,
        )
        base.update(kw)
        return types.SimpleNamespace(**base)

    def test_default_appends(self, tmp_path, monkeypatch, capsys):
        import json

        from tracker import ibkr, ibkr_sync

        class C:
            symbol, exchange, primaryExchange, currency = "MSFT", "NYSE", "", "USD"

        class P:
            contract, position, avgCost = C(), 5, 100.0

        monkeypatch.setattr(ibkr, "fetch_positions", lambda cfg: [P()])
        monkeypatch.setattr(ibkr, "load_config", lambda: {})
        p = tmp_path / "p.json"
        p.write_text(
            json.dumps(
                {
                    "base_currency": "CNY",
                    "holdings": [
                        {"symbol": "BTC-USD", "quantity": 1},
                        {"symbol": "600519.SS", "quantity": 10},
                    ],
                }
            ),
            encoding="utf-8",
        )
        ibkr_sync.run_sync(self._args(portfolio=str(p)))
        out = json.loads(capsys.readouterr().out)
        assert out["mode"] == "append"
        syms = sorted(h["symbol"] for h in json.loads(p.read_text())["holdings"])
        assert syms == ["600519.SS", "BTC-USD", "MSFT"]

    def test_overwrite_still_supported(self, tmp_path, monkeypatch, capsys):
        import json

        from tracker import ibkr, ibkr_sync

        class C:
            symbol, exchange, primaryExchange, currency = "MSFT", "NYSE", "", "USD"

        class P:
            contract, position, avgCost = C(), 5, 100.0

        monkeypatch.setattr(ibkr, "fetch_positions", lambda cfg: [P()])
        monkeypatch.setattr(ibkr, "load_config", lambda: {})
        p = tmp_path / "p.json"
        p.write_text(
            json.dumps({"base_currency": "CNY", "holdings": [{"symbol": "AAPL", "quantity": 1}]}),
            encoding="utf-8",
        )
        ibkr_sync.run_sync(self._args(portfolio=str(p), overwrite=True))
        out = json.loads(capsys.readouterr().out)
        assert out["mode"] == "overwrite"
        syms = [h["symbol"] for h in json.loads(p.read_text())["holdings"]]
        assert syms == ["MSFT"]

    def test_append_flag_is_compat_noop(self, tmp_path, monkeypatch, capsys):
        """旧调用方传的 --append 仍是缺省行为, 不会因此变成覆盖。"""
        import json

        from tracker import ibkr, ibkr_sync

        class C:
            symbol, exchange, primaryExchange, currency = "MSFT", "NYSE", "", "USD"

        class P:
            contract, position, avgCost = C(), 5, 100.0

        monkeypatch.setattr(ibkr, "fetch_positions", lambda cfg: [P()])
        monkeypatch.setattr(ibkr, "load_config", lambda: {})
        p = tmp_path / "p.json"
        p.write_text(
            json.dumps({"base_currency": "CNY", "holdings": [{"symbol": "AAPL", "quantity": 1}]}),
            encoding="utf-8",
        )
        ibkr_sync.run_sync(self._args(portfolio=str(p), append=True))
        out = json.loads(capsys.readouterr().out)
        assert out["mode"] == "append"
        syms = sorted(h["symbol"] for h in json.loads(p.read_text())["holdings"])
        assert syms == ["AAPL", "MSFT"]


class TestIbkrFixes:
    def test_lse_trailing_dot_stripped(self):
        """LSE 合约 symbol 带尾点 (BP.): 不剥会拼出 BP..L 且 parse 不报错."""
        assert ibkr_to_yahoo("BP.", "LSE", "", "GBP") == "BP.L"
        assert ibkr_to_yahoo("CSPX.", "LSE", "", "GBX") == "CSPX.L"
        # 空格类别股不受影响
        assert ibkr_to_yahoo("BRK B", "SMART", "NYSE", "USD") == "BRK-B"


class TestIbkrSessionFixes:
    def test_fetch_positions_refreshes_via_req_positions(self, monkeypatch):
        """长连接复用时必须重新 reqPositions, 不能返回建立连接时的旧缓存."""

        class _C:
            def __init__(self, sym):
                self.symbol = sym
                self.secType = "STK"

        class _Pos:
            def __init__(self, sym, sec_type="STK"):
                self.contract = _C(sym)
                self.contract.secType = sec_type

        class _IB:
            def __init__(self):
                self.req_calls = 0
                self.pos_calls = 0

            def positions(self):
                self.pos_calls += 1
                return [_Pos("OLD")]

            def reqPositions(self):
                self.req_calls += 1
                return [_Pos("NEW"), _Pos("CASH", sec_type="CASH")]

        fake = _IB()
        monkeypatch.setattr(ibkr_mod, "_get_client", lambda cfg: fake)
        positions = ibkr_mod.fetch_positions({"exchanges": {}})
        assert fake.req_calls == 1
        assert fake.pos_calls == 0
        assert [p.contract.symbol for p in positions] == ["NEW"]

    def test_fetch_positions_falls_back_to_positions_cache(self, monkeypatch):
        class _Pos:
            contract = types.SimpleNamespace(symbol="AAPL", secType="STK")

        class _IB:
            def positions(self):
                return [_Pos()]

        monkeypatch.setattr(ibkr_mod, "_get_client", lambda cfg: _IB())
        assert [p.contract.symbol for p in ibkr_mod.fetch_positions({"x": 1})] == [
            "AAPL"
        ]

    def test_get_client_reconnects_on_mode_or_market_data_change(self, monkeypatch):
        class _Event:
            def __init__(self):
                self.handlers = []

            def __iadd__(self, h):
                self.handlers.append(h)
                return self

            def __isub__(self, h):
                if h in self.handlers:
                    self.handlers.remove(h)
                return self

        class _IB:
            instances = []

            def __init__(self):
                self.connected = False
                self.disconnects = 0
                self.host = ""
                self.port = 0
                self.req_market_type = None
                self.RequestTimeout = None
                self.errorEvent = _Event()
                self.__class__.instances.append(self)

            def connect(self, host, port, clientId, **kwargs):
                self.host = host
                self.port = port
                self.connected = True

            def isConnected(self):
                return self.connected

            def disconnect(self):
                self.disconnects += 1
                self.connected = False

            def reqMarketDataType(self, kind):
                self.req_market_type = kind

        fake_mod = types.SimpleNamespace(IB=_IB, StartupFetchNONE=0)
        monkeypatch.setattr(ibkr_mod, "_ib_module", lambda: fake_mod)
        monkeypatch.setattr(ibkr_mod, "_client", None)
        monkeypatch.setattr(ibkr_mod, "_client_target", None)
        monkeypatch.setattr(ibkr_mod, "_unavailable", None)
        monkeypatch.setattr(
            ibkr_mod.ibkr_client_ids, "acquire", lambda base, exclude=(): base
        )
        monkeypatch.setattr(ibkr_mod.ibkr_client_ids, "release", lambda *a: None)
        base = {
            "host": "127.0.0.1",
            "client_id": 17,
            "connect_timeout": 1,
            "market_data_type": 3,
            "mode": "paper",
        }
        ib1 = ibkr_mod._get_client(dict(base))
        assert ib1 is _IB.instances[0] and ib1.port == 4002
        # 同目标复用连接
        assert ibkr_mod._get_client(dict(base)) is ib1
        # 切到 live: 断开旧连接并用 live 端口重连 (不会把模拟盘持仓当实盘)
        live = {**base, "mode": "live"}
        ib2 = ibkr_mod._get_client(live)
        assert ib2 is _IB.instances[1] and ib2.port == 4001
        assert ib1.disconnects == 1 and not ib1.connected
        # 切换市场数据类型也需要重连
        delayed = {**live, "market_data_type": 1}
        ib3 = ibkr_mod._get_client(delayed)
        assert ib3 is _IB.instances[2] and ib3.req_market_type == 1
        assert ib2.disconnects == 1

    def test_ibkr_requests_serialized_across_threads(self, monkeypatch):
        """两个线程并发搜索时共用连接的阻塞请求必须串行 (ib_async 非线程安全)."""
        import threading

        state = {"active": 0, "max": 0}
        guard = threading.Lock()

        class _IB:
            def reqMatchingSymbols(self, pattern):
                with guard:
                    state["active"] += 1
                    state["max"] = max(state["max"], state["active"])
                time.sleep(0.05)
                with guard:
                    state["active"] -= 1
                return []

        monkeypatch.setattr(ibkr_mod, "_get_client", lambda cfg: _IB())
        errors = []

        def worker(pat):
            try:
                ibkr_mod.search_matches(pat, cfg={"x": 1})
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        threads = [
            threading.Thread(target=worker, args=(p,)) for p in ("AA", "BB")
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors
        assert state["max"] == 1

    def test_pence_quote_accepts_mixed_case_gbp_symbol(self):
        assert ibkr_mod._is_pence_quote("KAP.IL", "GBp") is True
        q = quote_from_ticker(
            "KAP.IL", FakeTicker(price=6440.0, close=6320.0, currency="GBp")
        )
        assert q.currency == "GBP"
        assert q.price == pytest.approx(64.4)


class TestIbkrNegativeCacheAndUnavailableScope:
    def test_invalid_symbol_does_not_poison_no_data_cache(self, monkeypatch):
        """全部代码 qualify 失败时不能当成「账户无行情订阅」负缓存 5 分钟."""
        monkeypatch.setattr(ibkr_mod, "_no_data_until", 0.0)

        class _Contract:
            pass

        monkeypatch.setattr(
            ibkr_mod,
            "_ib_module",
            lambda: types.SimpleNamespace(Contract=_Contract),
        )

        class _IB:
            def qualifyContracts(self, *contracts):
                return [None for _ in contracts]

        monkeypatch.setattr(ibkr_mod, "_get_client", lambda cfg: _IB())
        quotes, reason = ibkr_mod.get_quotes_ibkr(
            [parse("BAD")], cfg={"exchanges": {}}
        )
        assert quotes == {} and reason is None
        assert ibkr_mod._no_data_until == 0.0
        # 已知无此合约: 冷却期内不再重复 qualify (避免每轮刷 Error 200)
        calls = {"qualify": 0}

        class _CountingIB(_IB):
            def qualifyContracts(self, *contracts):
                calls["qualify"] += 1
                return [None for _ in contracts]

        monkeypatch.setattr(ibkr_mod, "_get_client", lambda cfg: _CountingIB())
        quotes2, reason2 = ibkr_mod.get_quotes_ibkr(
            [parse("BAD")], cfg={"exchanges": {}}
        )
        assert quotes2 == {} and reason2 is None
        assert calls["qualify"] == 0
        ibkr_mod._bad_contracts_until.clear()

    def test_unavailable_cooldown_is_scoped_to_failed_target(self, monkeypatch):
        """paper 连接失败的 60s 冷却不应挡住切到 live 的首次尝试."""
        monkeypatch.setattr(ibkr_mod, "_client", None)
        monkeypatch.setattr(ibkr_mod, "_client_target", None)
        target_paper = ("127.0.0.1", 4002, 3)
        monkeypatch.setattr(
            ibkr_mod, "_unavailable", ("paper refused", time.time())
        )
        monkeypatch.setattr(ibkr_mod, "_unavailable_target", target_paper)
        created = []

        class _Event:
            def __init__(self):
                self.handlers = []

            def __iadd__(self, h):
                self.handlers.append(h)
                return self

            def __isub__(self, h):
                if h in self.handlers:
                    self.handlers.remove(h)
                return self

        class _IB:
            def __init__(self):
                self.connected = False
                self.RequestTimeout = None
                self.errorEvent = _Event()
                created.append(self)

            def connect(self, host, port, clientId, **kwargs):
                self.port = port
                self.connected = True

            def isConnected(self):
                return self.connected

            def disconnect(self):
                self.connected = False

            def reqMarketDataType(self, kind):
                pass

        fake_mod = types.SimpleNamespace(IB=_IB, StartupFetchNONE=0)
        monkeypatch.setattr(ibkr_mod, "_ib_module", lambda: fake_mod)
        monkeypatch.setattr(
            ibkr_mod.ibkr_client_ids, "acquire", lambda base, exclude=(): base
        )
        monkeypatch.setattr(ibkr_mod.ibkr_client_ids, "release", lambda *a: None)
        base = {
            "host": "127.0.0.1",
            "client_id": 17,
            "connect_timeout": 1,
            "market_data_type": 3,
            "mode": "live",
        }
        live = ibkr_mod._get_client(base)
        assert live is created[0] and live.port == 4001


def test_positions_to_rows_cross_currency_migration_drops_old_cost():
    """BRFS(USD NYSE ADR) → MBRF3.SA(BRL): 不能把美元成本直接当 BRL 成本入账."""
    rows, skipped = ibkr_mod.positions_to_rows(
        [FakePosition(FakeContract("BRFS", "NYSE", "USD"), 10.0, 5.0)]
    )
    assert len(rows) == 1
    assert rows[0]["symbol"] == "MBRF3.SA"
    assert "avg_cost" not in rows[0]
    assert any("跨币种迁移" in s and "USD→BRL" in s for s in skipped)
    # 同币种迁移仍保留成本 (ERJ→EMBJ 均为 USD)
    rows2, skipped2 = ibkr_mod.positions_to_rows(
        [FakePosition(FakeContract("ERJ", "NYSE", "USD"), 10.0, 20.0)]
    )
    assert rows2[0]["symbol"] == "EMBJ"
    assert rows2[0]["avg_cost"] == 20.0
    assert any("ERJ → EMBJ" in s for s in skipped2)


def test_competing_live_session_aborts_remaining_chunks_and_cools_down(monkeypatch):
    """Error 10197 竞争会话: 首块即停, 不刷剩余块, 冷却期内直接降级."""
    from tracker.symbols import parse

    ibkr_mod._competing_until = 0.0
    calls: list[int] = []
    try:
        monkeypatch.setattr(ibkr_mod, "_get_client", lambda cfg: object())
        monkeypatch.setattr(ibkr_mod.time, "sleep", lambda s: None)

        def _chunk(ib, m, chunk, cfg, stats=None):
            calls.append(len(chunk))
            ibkr_mod._watch_ib_error(0, 10197, "competing live session", None)
            return {}

        monkeypatch.setattr(ibkr_mod, "_ibkr_chunk_quotes", _chunk)
        syms = [parse(f"COMP{i:03d}") for i in range(250)]
        quotes, reason = ibkr_mod.get_quotes_ibkr(syms, cfg={"exchanges": {}})
        assert quotes == {}
        assert len(calls) == 1  # 只发第一块, 不再打满剩余 250 个合约
        assert reason and "竞争" in reason
        assert ibkr_mod._competing_until > time.time()

        quotes2, reason2 = ibkr_mod.get_quotes_ibkr(syms, cfg={"exchanges": {}})
        assert quotes2 == {}
        assert len(calls) == 1  # 冷却期内不发起新块
        assert reason2 and "冷却" in reason2
    finally:
        ibkr_mod._competing_until = 0.0
