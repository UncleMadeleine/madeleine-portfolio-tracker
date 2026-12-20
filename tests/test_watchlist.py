import json

import pandas as pd
import pytest

from tracker.prices import Quote
from tracker.rules import (
    STATUS_LOWER_1,
    STATUS_LOWER_2,
    STATUS_NO_DATA,
    STATUS_UPPER_1,
    STATUS_UPPER_2,
    STATUS_WITHIN,
)
from tracker.services.watchlist import (
    build_watchlist_view,
    entries_for,
    entries_for_market,
    fetch_watchlist_view,
    list_names,
    market_names,
    merge_entries,
    sort_watchlist,
    triggered_entries,
)
from tracker.storage import normalize_watch_entry
from tracker.watchlist import load_watchlist, parse_lists


def q(sym, price, ccy="USD"):
    return Quote(
        symbol=sym,
        name=sym,
        price=price,
        prev_close=price,
        change_pct=1.0,
        currency=ccy,
    )


def test_statuses_and_distances_backward_compat():
    entries = [
        {"symbol": "AAA", "upper": 100.0, "lower": 50.0},
        {"symbol": "BBB", "upper": 200.0, "lower": 100.0},
        {"symbol": "CCC", "lower": 90.0},
    ]
    quotes = {"AAA": q("AAA", 110.0), "BBB": q("BBB", 150.0), "CCC": q("CCC", 80.0)}
    view, issues = build_watchlist_view(entries, quotes)
    assert issues == []
    m = view.set_index("symbol")["status"]
    assert m["AAA"] == STATUS_UPPER_1
    assert m["BBB"] == STATUS_WITHIN
    assert m["CCC"] == STATUS_LOWER_1
    row = view.set_index("symbol").loc["BBB"]
    assert abs(row["dist_upper_1_pct"] - (200 / 150 - 1) * 100) < 1e-9
    # 距离口径统一为「触发还需变动百分之几」: 下限为负 = 还需下跌
    assert abs(row["dist_lower_1_pct"] - (100 / 150 - 1) * 100) < 1e-9
    assert view.iloc[-1]["symbol"] == "BBB"
    trig = triggered_entries(view)
    assert set(trig["symbol"]) == {"AAA", "CCC"}


def test_two_level_thresholds():
    entries = [
        {"symbol": "AAA", "upper_1": 100.0, "upper_2": 120.0},
        {"symbol": "BBB", "upper_1": 100.0, "upper_2": 120.0},
        {"symbol": "CCC", "lower_1": 100.0, "lower_2": 80.0},
        {"symbol": "DDD", "lower_1": 100.0, "lower_2": 80.0},
    ]
    quotes = {
        "AAA": q("AAA", 125.0),
        "BBB": q("BBB", 110.0),
        "CCC": q("CCC", 90.0),
        "DDD": q("DDD", 75.0),
    }
    view, _ = build_watchlist_view(entries, quotes)
    m = view.set_index("symbol")["status"]
    assert m["AAA"] == STATUS_UPPER_2
    assert m["BBB"] == STATUS_UPPER_1
    assert m["CCC"] == STATUS_LOWER_1
    assert m["DDD"] == STATUS_LOWER_2
    row = view.set_index("symbol").loc["BBB"]
    assert abs(row["dist_upper_1_pct"] - (100 / 110 - 1) * 100) < 1e-9
    assert abs(row["dist_upper_2_pct"] - (120 / 110 - 1) * 100) < 1e-9


def test_two_level_one_side_only():
    entries = [
        {"symbol": "AAA", "upper_2": 100.0},
        {"symbol": "BBB", "lower_1": 100.0},
        {"symbol": "CCC", "lower_2": 80.0},
    ]
    quotes = {"AAA": q("AAA", 105.0), "BBB": q("BBB", 90.0), "CCC": q("CCC", 70.0)}
    view, _ = build_watchlist_view(entries, quotes)
    m = view.set_index("symbol")["status"]
    assert m["AAA"] == STATUS_UPPER_2
    assert m["BBB"] == STATUS_LOWER_1
    assert m["CCC"] == STATUS_LOWER_2


def test_backward_compat_old_keys():
    view, _ = build_watchlist_view(
        [{"symbol": "AAA", "upper": 100.0, "lower": 50.0}], {"AAA": q("AAA", 110.0)}
    )
    assert view.iloc[0]["upper_1"] == 100.0
    assert view.iloc[0]["lower_1"] == 50.0
    assert view.iloc[0]["status"] == STATUS_UPPER_1
    assert pd.isna(view.iloc[0]["upper_2"])
    assert pd.isna(view.iloc[0]["lower_2"])


def test_boundary_equality_inclusive():
    view, _ = build_watchlist_view(
        [{"symbol": "AAA", "upper_1": 100.0}], {"AAA": q("AAA", 100.0)}
    )
    assert view.iloc[0]["status"] == STATUS_UPPER_1
    view2, _ = build_watchlist_view(
        [{"symbol": "AAA", "lower_1": 100.0}], {"AAA": q("AAA", 100.0)}
    )
    assert view2.iloc[0]["status"] == STATUS_LOWER_1
    view3, _ = build_watchlist_view(
        [{"symbol": "AAA", "upper_2": 100.0}], {"AAA": q("AAA", 100.0)}
    )
    assert view3.iloc[0]["status"] == STATUS_UPPER_2
    view4, _ = build_watchlist_view(
        [{"symbol": "AAA", "lower_2": 100.0}], {"AAA": q("AAA", 100.0)}
    )
    assert view4.iloc[0]["status"] == STATUS_LOWER_2


def test_columns_stable_across_scopes_with_different_metrics():
    """不同范围内首行 metric/阈值列不同, 表头列顺序也必须一致."""
    entries = [
        {"symbol": "AAA", "metric": "price", "upper_1": 100.0, "lower_2": 50.0},
        {"symbol": "BBB", "metric": "pb", "lower_1": 80.0},
        {"symbol": "CCC", "metric": "mcap", "upper_2": 120.0},
    ]
    quotes = {
        "AAA": q("AAA", 90.0),
        "BBB": Quote(
            symbol="BBB", name="BBB", price=100.0, prev_close=99.0,
            change_pct=1.0, currency="USD", book_value=20.0,
        ),
        "CCC": Quote(
            symbol="CCC", name="CCC", price=90.0, prev_close=89.0,
            change_pct=1.0, currency="USD", market_cap=2e11,
        ),
    }
    views = [
        build_watchlist_view([e], quotes)[0]
        for e in entries
    ]
    full, _ = build_watchlist_view(entries, quotes)
    views.append(full)
    base = list(full.columns)
    for v in views:
        # 子范围缺的列可以没有, 但已有列必须保持全表的相对顺序
        assert list(v.columns) == [c for c in base if c in v.columns]


def test_no_thresholds():
    view, issues = build_watchlist_view(
        [{"symbol": "BRK-B"}], {"BRK-B": q("BRK-B", 300.0)}
    )
    assert issues == []
    row = view.iloc[0]
    assert row["status"] == STATUS_WITHIN
    assert pd.isna(row["upper_1"])
    assert pd.isna(row["lower_1"])
    assert not row["triggered"]


def test_missing_quote_and_bad_symbol():
    entries = [
        {"symbol": "NOPE.HK", "lower_1": 1.0},
        {"symbol": "BAD.ZZ", "upper_1": 1.0},
        {"symbol": "AAPL", "upper_1": 999.0},
    ]
    view, issues = build_watchlist_view(entries, {"AAPL": q("AAPL", 100.0)})
    # 取数失败不再静默丢弃: 坏代码也在主表留一行占位 (STATUS_NO_DATA),
    # 否则监控数量悄悄变少而用户无从发现。总数 = 3 (1 正常 + 2 占位)
    assert len(view) == 3
    assert len(issues) == 2
    assert any("NOPE.HK" in i for i in issues)
    assert any("BAD.ZZ" in i for i in issues)
    # 两条占位行都不算触发 —— 无数据不能变成告警噪音
    assert set(view.loc[view["status"] == STATUS_NO_DATA, "symbol"]) == {
        "NOPE.HK",
        "BAD.ZZ",
    }
    assert not view.loc[view["status"] == STATUS_NO_DATA, "triggered"].any()
    # 占位行价格为空, 下游据此渲染 "-" 而不是编一个数
    assert view.loc[view["symbol"] == "NOPE.HK", "price"].isna().all()


def test_numeric_string_thresholds():
    view, _ = build_watchlist_view(
        [{"symbol": "AAA", "upper_1": "120", "lower_1": "80"}], {"AAA": q("AAA", 100.0)}
    )
    row = view.iloc[0]
    assert row["upper_1"] == 120.0
    assert row["lower_1"] == 80.0
    assert row["status"] == STATUS_WITHIN


def test_sort_default_triggered_first():
    view = pd.DataFrame(
        [
            {"symbol": "BBB", "triggered": False, "change_pct": 1.0},
            {"symbol": "AAA", "triggered": True, "change_pct": 2.0},
        ]
    )
    out = sort_watchlist(view, "default")
    assert list(out["symbol"]) == ["AAA", "BBB"]


def test_sort_severity_order():
    view = pd.DataFrame(
        [
            {"symbol": "A", "status": STATUS_WITHIN, "change_pct": 0.0},
            {"symbol": "B", "status": STATUS_UPPER_2, "change_pct": 0.0},
            {"symbol": "C", "status": STATUS_LOWER_1, "change_pct": 0.0},
            {"symbol": "D", "status": STATUS_UPPER_1, "change_pct": 0.0},
            {"symbol": "E", "status": STATUS_LOWER_2, "change_pct": 0.0},
        ]
    )
    out = sort_watchlist(view, "severity")
    # 下限 II (深跌破) 严重度高于下限 I (浅跌破), 与 evaluate_thresholds 一致
    assert list(out["symbol"]) == ["B", "D", "E", "C", "A"]
    assert "status_rank" not in out.columns


def test_sort_change_desc_and_asc():
    view = pd.DataFrame(
        [
            {"symbol": "A", "change_pct": 2.0},
            {"symbol": "B", "change_pct": -3.0},
            {"symbol": "C", "change_pct": 1.0},
        ]
    )
    desc = sort_watchlist(view, "change_desc")
    assert list(desc["symbol"]) == ["A", "C", "B"]
    asc = sort_watchlist(view, "change_asc")
    assert list(asc["symbol"]) == ["B", "C", "A"]


def test_sort_empty():
    out = sort_watchlist(pd.DataFrame(), "severity")
    assert out.empty


def test_load_migrates_old_flat_format(tmp_path):
    f = tmp_path / "w.json"
    f.write_text(
        json.dumps({"watchlist": [{"symbol": "AAPL", "upper_1": 100}]}),
        encoding="utf-8",
    )
    data = load_watchlist(f)
    assert list_names(data) == ["默认"]
    assert data["watchlist"] == [
        {"symbol": "AAPL", "upper_1": 100, "lists": ["默认"], "type": "global"}
    ]


def test_load_migrates_old_nested_format(tmp_path):
    f = tmp_path / "w.json"
    f.write_text(
        json.dumps({"watchlists": {"科技": [{"symbol": "AAPL", "upper_1": 100}]}}),
        encoding="utf-8",
    )
    data = load_watchlist(f)
    assert list_names(data) == ["科技"]
    assert data["watchlist"] == [
        {"symbol": "AAPL", "upper_1": 100, "lists": ["科技"], "type": "global"}
    ]


def test_load_new_format(tmp_path):
    f = tmp_path / "w.json"
    f.write_text(
        json.dumps({"watchlist": [{"symbol": "AAPL", "lists": ["科技", "美股"]}]}),
        encoding="utf-8",
    )
    data = load_watchlist(f)
    assert list_names(data) == ["科技", "美股"]
    assert entries_for(data, "科技") == [
        {"symbol": "AAPL", "lists": ["科技", "美股"], "type": "global"}
    ]


def test_load_missing_file(tmp_path):
    data = load_watchlist(tmp_path / "nope.json")
    assert data == {"watchlist": []}
    assert list_names(data) == ["默认"]


def test_list_names_and_entries():
    data = {
        "watchlist": [
            {"symbol": "A", "lists": ["默认"]},
            {"symbol": "B", "lists": ["科技", "美股"]},
            {"symbol": "C", "lists": ["科技"]},
        ]
    }
    assert list_names(data) == ["默认", "科技", "美股"]
    assert entries_for(data, "默认") == [{"symbol": "A", "lists": ["默认"]}]
    assert entries_for(data, "默认,科技") == [
        {"symbol": "A", "lists": ["默认"]},
        {"symbol": "B", "lists": ["科技", "美股"]},
        {"symbol": "C", "lists": ["科技"]},
    ]
    assert entries_for(data, "科技") == [
        {"symbol": "B", "lists": ["科技", "美股"]},
        {"symbol": "C", "lists": ["科技"]},
    ]
    assert entries_for(data, "美股") == [{"symbol": "B", "lists": ["科技", "美股"]}]
    assert entries_for(data) == [
        {"symbol": "A", "lists": ["默认"]},
        {"symbol": "B", "lists": ["科技", "美股"]},
        {"symbol": "C", "lists": ["科技"]},
    ]


def test_market_names_and_entries_ignore_free_lists():
    """顶部市场分组按代码解析的市场划分, 不读取 lists 自由分组."""
    data = {
        "watchlist": [
            {"symbol": "AAPL", "lists": ["科技"]},
            {"symbol": "0700.HK", "lists": ["科技", "港股"]},
            {"symbol": "600519.SS", "lists": ["白酒"]},
            {"symbol": "BTC-USD", "lists": ["加密"]},
            {"symbol": "BAD.ZZ", "lists": ["科技"]},
        ]
    }
    assert market_names(data) == ["美股", "港股", "A股", "加密货币"]
    assert market_names({"watchlist": []}) == []
    assert entries_for_market(data, "港股") == [data["watchlist"][1]]
    assert entries_for_market(data, "美股") == [data["watchlist"][0]]
    # lists 自由分组名不是市场, 命中不到
    assert entries_for_market(data, "科技") == []
    # 无法解析市场的代码只出现在「全部」
    assert [e["symbol"] for e in entries_for_market(data)] == [
        "AAPL",
        "0700.HK",
        "600519.SS",
        "BTC-USD",
        "BAD.ZZ",
    ]
    assert len(entries_for_market(data, None)) == len(data["watchlist"])


def test_market_grouping_dedupes_same_symbol():
    data = {
        "watchlist": [
            {"symbol": "AAPL", "lists": ["科技"], "upper_1": 150.0},
            {"symbol": "AAPL", "lists": ["美股"], "upper_1": 150.0},
        ]
    }
    assert market_names(data) == ["美股"]
    assert len(entries_for_market(data, "美股")) == 1


def test_merge_entries_flat():
    data = {
        "watchlist": [
            {"symbol": "A", "lists": ["默认"]},
            {"symbol": "B", "lists": ["科技", "美股"]},
        ]
    }
    merged = merge_entries(data)
    assert [e["symbol"] for e in merged] == ["A", "B"]


def test_same_symbol_in_multiple_lists():
    data = {
        "watchlist": [
            {"symbol": "TSLA", "lists": ["科技", "美股"], "upper_1": 420},
            {"symbol": "NVDA", "lists": ["科技"], "upper_1": 260},
        ]
    }
    assert entries_for(data, "科技") == [data["watchlist"][0], data["watchlist"][1]]
    assert entries_for(data, "美股") == [data["watchlist"][0]]
    # 全部视图一个代码只出现一次 (集中配置)
    assert [e["symbol"] for e in merge_entries(data)] == ["TSLA", "NVDA"]


def test_parse_lists():
    assert parse_lists("科技,美股") == ["科技", "美股"]
    assert parse_lists("科技，美股") == ["科技", "美股"]
    assert parse_lists(["科技", "美股"]) == ["科技", "美股"]
    assert parse_lists("") == ["默认"]
    assert parse_lists(None) == ["默认"]
    assert parse_lists(float("nan")) == ["默认"]


def test_normalize_watch_entry_symbol_alias_to_canonical():
    """symbol 经 parse 归一: 别名后缀 .SG→.SI, .SH→.SS, 港股补零 (回归:
    其他 agent 导入 watchlist 时 .SI/.SG 无法识别/别名残留裂成两条)。"""
    assert normalize_watch_entry({"symbol": "D05.SG"})["symbol"] == "D05.SI"
    assert normalize_watch_entry({"symbol": "600519.SH"})["symbol"] == "600519.SS"
    assert normalize_watch_entry({"symbol": "00700.HK"})["symbol"] == "0700.HK"
    assert normalize_watch_entry({"symbol": "d05.si"})["symbol"] == "D05.SI"
    # 无法识别的代码保留原串 (取数/视图层报真实错误)
    assert normalize_watch_entry({"symbol": "BAD.ZZ"})["symbol"] == "BAD.ZZ"


def test_normalize_watch_entry_no_alias_split(tmp_path):
    """同一代码的别名与规范形态保存后收敛为一条 (write path 唯一入口)."""
    from tracker.storage import save_watchlist

    f = tmp_path / "w.json"
    save_watchlist(
        {
            "watchlist": [
                {"symbol": "D05.SI", "lists": ["A"]},
                {"symbol": "D05.SG", "lists": ["B"], "upper_1": 80},
            ]
        },
        f,
    )
    data = load_watchlist(f)
    d05 = [e for e in data["watchlist"] if e["symbol"].startswith("D05")]
    assert len(d05) == 1
    assert d05[0]["symbol"] == "D05.SI"
    assert set(d05[0]["lists"]) == {"A", "B"}
    assert d05[0]["upper_1"] == 80


class TestWatchlistViewFixes:
    def test_merge_entries_dedupes_same_symbol(self):
        """同代码多条 (外部编辑/旧文件) 读路径去重, lists 并集."""
        data = {
            "watchlist": [
                {"symbol": "AAPL", "lists": ["科技"], "upper_1": 150.0},
                {"symbol": "AAPL", "lists": ["美股"], "upper_1": 150.0},
            ]
        }
        merged = merge_entries(data)
        assert len(merged) == 1
        assert set(merged[0]["lists"]) == {"科技", "美股"}
        # entries_for 同样去重 (report/snapshot 的入口)
        assert len(entries_for(data, "科技")) == 1

    def test_load_watchlist_dedupes(self, tmp_path):
        from tracker.storage import load_watchlist

        p = tmp_path / "wl.json"
        p.write_text(
            json.dumps(
                {
                    "watchlist": [
                        {"symbol": "AAPL", "lists": ["A"]},
                        {"symbol": "AAPL", "lists": ["B"]},
                    ]
                }
            ),
            encoding="utf-8",
        )
        loaded = load_watchlist(p)
        assert len(loaded["watchlist"]) == 1
        assert set(loaded["watchlist"][0]["lists"]) == {"A", "B"}

    def test_metric_only_entries_honor_handwritten_and_columns(self):
        """无阈值的 pb/mcap 条目: 手写值优先, book_value/market_cap 列回落.

        修复前 else 分支直接取行情现值, 手写 pb/mcap 被忽略且两列恒空,
        与带阈值条目的口径不一致。
        """
        entries = [
            {"symbol": "AAPL", "metric": "mcap"},  # 无阈值, 有行情市值
            {"symbol": "NVDA", "metric": "pb", "pb": 20.0},  # 无阈值, 手写 BVPS
        ]
        quotes = {
            "AAPL": Quote(
                symbol="AAPL", name="Apple", price=200.0, prev_close=190.0,
                change_pct=5.0, currency="USD", market_cap=3e12,
            ),
            "NVDA": Quote(
                symbol="NVDA", name="NV", price=100.0, prev_close=99.0,
                change_pct=1.0, currency="USD",
            ),
        }
        view, issues = build_watchlist_view(entries, quotes)
        row = view.set_index("symbol")
        assert row.loc["AAPL", "market_cap"] == 3e12
        assert row.loc["AAPL", "base_value"] == 3e12
        # 手写 BVPS=20 优先 (行情无 book_value), 列同样回落
        assert row.loc["NVDA", "book_value"] == 20.0
        assert row.loc["NVDA", "base_value"] == pytest.approx(5.0)
        assert issues == []

    def test_fundamentals_not_fetched_for_tracking_only(self, monkeypatch):
        """无阈值仅跟踪的 pb/mcap 条目不发基本面请求."""
        calls = []

        def boom(symbols):
            calls.append(list(symbols))
            return {s: None for s in symbols}

        monkeypatch.setattr("tracker.fundamentals.fetch_book_values", boom)
        monkeypatch.setattr("tracker.fundamentals.fetch_market_caps", boom)
        entries = [{"symbol": "AAPL", "metric": "pb"}]  # 无阈值
        quotes = {
            "AAPL": Quote(
                symbol="AAPL", name="Apple", price=200.0, prev_close=190.0,
                change_pct=5.0, currency="USD",
            )
        }
        view, _ = build_watchlist_view(entries, quotes)
        assert calls == []
        assert view.iloc[0]["base_value"] is None or pd.isna(
            view.iloc[0]["base_value"]
        )

    def test_fund_syms_uses_normalized_symbol(self, monkeypatch):
        """别名条目 (600519.SH) 也能按归一代码取到基本面 (键不漂移)."""
        fetched = {}

        def fake_bv(symbols):
            fetched.update({s: 12.5 for s in symbols})
            return dict(fetched)

        monkeypatch.setattr("tracker.fundamentals.fetch_book_values", fake_bv)
        entries = [{"symbol": "600519.SH", "metric": "pb", "upper_1": 5.0}]
        quotes = {
            "600519.SS": Quote(
                symbol="600519.SS", name="Kweichow", price=1500.0,
                prev_close=1480.0, change_pct=1.3, currency="CNY",
            )
        }
        view, issues = build_watchlist_view(entries, quotes)
        assert "600519.SS" in fetched
        assert view.iloc[0]["base_value"] == pytest.approx(1500.0 / 12.5)
        assert issues == []

    def test_parse_error_issue_not_duplicated(self, monkeypatch):
        """无法解析的代码在取数层/视图层只记一条 issue."""
        monkeypatch.setattr(
            "tracker.prices.get_quotes",
            lambda syms, **kw: ({}, {str(s): f"无法识别的交易所后缀: {s}" for s in syms}, []),
        )
        _, issues = fetch_watchlist_view([{"symbol": "BAD.ZZ"}])
        assert issues == ["BAD.ZZ: 无法识别的交易所后缀: BAD.ZZ"]
