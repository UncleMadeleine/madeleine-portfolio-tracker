"""代码审查修复的回归测试 (超时/退避/状态持久化/日期与空值边界)."""

from __future__ import annotations

import json
import sys
import threading
import time
from types import SimpleNamespace

import pandas as pd
import pytest

from tracker import cache as cache_mod
from tracker import cache_domains, filings, filings_markets, fx, fundamentals, importer
from tracker import prices, storage, util, yahoo_data
from tracker import ibkr as ibkr_mod
from tracker import longport as lp
from tracker import webdav as dav
from tracker.providers import stock_akshare
from tracker.providers import crypto as crypto_mod
from tracker.providers.base import Quote
from tracker.symbols import parse as _parse_symbol


# ---------------------------------------------------------------------------
# 超时保护
# ---------------------------------------------------------------------------


def test_yahoo_info_has_hard_timeout(monkeypatch):
    gate = threading.Event()

    class _T:
        def get_info(self):
            gate.wait(2)
            return {}

    class _FakeYf:
        def Ticker(self, symbol):  # noqa: N802
            return _T()

    monkeypatch.setattr(yahoo_data, "_yf", lambda: _FakeYf())
    monkeypatch.setattr(yahoo_data, "INFO_TIMEOUT", 0.05)
    try:
        with pytest.raises(TimeoutError):
            yahoo_data.info("AAPL")
    finally:
        gate.set()


def test_longport_positions_call_has_hard_timeout(monkeypatch):
    gate = threading.Event()

    class _Ctx:
        def stock_positions(self):
            gate.wait(2)
            return SimpleNamespace(channels=[])

    class _Api:
        def TradeContext(self, cfg):  # noqa: N802
            return _Ctx()

    monkeypatch.setattr(lp, "_sdk", lambda: _Api())
    monkeypatch.setattr(lp, "_RPC_TIMEOUT", 0.05)
    try:
        t0 = time.monotonic()
        with pytest.raises(RuntimeError, match="长桥持仓查询失败"):
            lp.fetch_stock_positions()
        assert time.monotonic() - t0 < 1.0
    finally:
        gate.set()


# ---------------------------------------------------------------------------
# IBKR 瞬时失败不误写 5 分钟无行情冷却
# ---------------------------------------------------------------------------


def test_ibkr_transient_chunk_failure_does_not_set_no_data_cooldown(monkeypatch):
    monkeypatch.setattr(ibkr_mod, "_no_data_until", 0.0)
    monkeypatch.setattr(ibkr_mod, "_competing_until", 0.0)
    monkeypatch.setattr(ibkr_mod, "_bad_contracts_until", {})
    monkeypatch.setattr(ibkr_mod, "_get_client", lambda cfg: object())

    def _chunk(ib, m, chunk, cfg, stats=None):
        if stats is not None:
            stats["qualified"] = len(chunk)
            stats["failed"] = 1
        return {}

    monkeypatch.setattr(ibkr_mod, "_ibkr_chunk_quotes", _chunk)
    quotes, reason = ibkr_mod.get_quotes_ibkr(
        [_parse_symbol("AAPL")], cfg={"exchanges": {}}
    )
    assert quotes == {} and reason is None
    assert ibkr_mod._no_data_until == 0.0


# ---------------------------------------------------------------------------
# FX 失败冷却与空表/列异常
# ---------------------------------------------------------------------------


def test_fx_cfets_empty_table_enters_fail_cooldown(monkeypatch):
    monkeypatch.setattr(fx, "_cfets_cache", (0.0, {}))
    monkeypatch.setattr(fx, "_cfets_fail_until", 0.0)
    calls = {"n": 0}

    class _FakeAk:
        def fx_spot_quote(self, **kw):
            calls["n"] += 1
            return pd.DataFrame()

    monkeypatch.setitem(sys.modules, "akshare", _FakeAk())
    assert fx._cfets_table() == {"CNY": 1.0}
    assert fx._cfets_table() == {"CNY": 1.0}
    assert calls["n"] == 1
    assert fx._cfets_fail_until > time.time()


def test_fx_cfets_schema_error_enters_fail_cooldown(monkeypatch):
    monkeypatch.setattr(fx, "_cfets_cache", (0.0, {}))
    monkeypatch.setattr(fx, "_cfets_fail_until", 0.0)
    calls = {"n": 0}

    class _FakeAk:
        def fx_spot_quote(self, **kw):
            calls["n"] += 1
            return pd.DataFrame({"wrong": [1]})

    monkeypatch.setitem(sys.modules, "akshare", _FakeAk())
    assert fx._cfets_table() == {"CNY": 1.0}
    assert fx._cfets_table() == {"CNY": 1.0}
    assert calls["n"] == 1
    assert fx._cfets_fail_until > time.time()


def test_fx_yahoo_pair_failure_is_short_cached(monkeypatch):
    monkeypatch.setattr(fx, "_pair_cache", {})
    monkeypatch.setattr(fx, "_pair_fail_until", {})
    calls = {"n": 0}

    def _boom(*args, **kwargs):
        calls["n"] += 1
        raise TimeoutError("yahoo down")

    monkeypatch.setattr(fx.yahoo_data, "history", _boom)
    assert fx._yahoo_pair("USDCNY=X") is None
    assert fx._yahoo_pair("USDCNY=X") is None
    assert calls["n"] == 1


# ---------------------------------------------------------------------------
# 缓存时间戳应在请求完成后取
# ---------------------------------------------------------------------------


def test_ak_quote_cache_timestamp_is_after_slow_request(monkeypatch):
    clock = {"now": 100.0}
    monkeypatch.setattr(
        stock_akshare, "time", SimpleNamespace(time=lambda: clock["now"])
    )
    monkeypatch.setattr(stock_akshare, "_ak_quote_cache", {})
    monkeypatch.setattr(stock_akshare, "_ak_quote_inflight", {})
    calls = {"n": 0}

    def _fetch(secid):
        calls["n"] += 1
        clock["now"] = 106.0  # 请求耗时 6s > 5s TTL
        return {"price": "10"}

    monkeypatch.setattr(stock_akshare, "_ak_quote_fetch", _fetch)
    p = _parse_symbol("600519.SS")
    assert stock_akshare._ak_quote_raw(p) == {"price": "10"}
    clock["now"] = 107.0
    assert stock_akshare._ak_quote_raw(p) == {"price": "10"}
    assert calls["n"] == 1


def test_binance_spot_cache_timestamp_is_after_slow_request(monkeypatch):
    clock = {"now": 100.0}
    monkeypatch.setattr(
        crypto_mod, "time", SimpleNamespace(time=lambda: clock["now"])
    )
    monkeypatch.setattr(crypto_mod, "_spot_cache", {})
    monkeypatch.setattr(crypto_mod, "_spot_inflight", {})
    calls = {"n": 0}

    def _get(path, params=None):
        calls["n"] += 1
        clock["now"] = 106.0
        return {"lastPrice": "5"}

    monkeypatch.setattr(crypto_mod, "_get", _get)
    assert crypto_mod._binance_spot_raw("BTCUSDT") == {"lastPrice": "5"}
    clock["now"] = 107.0
    assert crypto_mod._binance_spot_raw("BTCUSDT") == {"lastPrice": "5"}
    assert calls["n"] == 1


# ---------------------------------------------------------------------------
# 显式源顺序 / GC 结果 / 日期归一
# ---------------------------------------------------------------------------


def test_get_quote_with_configured_order_is_source_strict(monkeypatch):
    from tracker import source_order
    from tracker.providers import orchestration as orch

    monkeypatch.setattr(orch, "neg_cached", lambda yahoo: False)
    monkeypatch.setattr(orch, "neg_clear", lambda yahoo: None)
    monkeypatch.setattr(
        source_order,
        "configured",
        lambda domain, channel: ["yfinance"]
        if (domain, channel) == ("global", "quote")
        else None,
    )
    monkeypatch.setattr(
        storage,
        "load_settings",
        lambda *a, **k: {"use_ibkr": False, "use_longport": False},
    )
    seen = {}

    def _fake_get_quotes(symbols, **kw):
        seen.update(kw)
        return (
            {
                symbols[0]: Quote(
                    symbols[0], "Apple", 10.0, 9.0, 1.0, "USD", source="yfinance"
                )
            },
            {},
            [],
        )

    monkeypatch.setattr(prices, "get_quotes", _fake_get_quotes)
    assert prices.get_quote("AAPL").price == 10.0
    assert seen["source_strict"] is True


def test_skipped_gc_result_includes_dry_run(monkeypatch):
    monkeypatch.setattr(cache_domains, "_cache_scope", lambda: (None, "空"))
    assert cache_domains.prune_orphans(dry_run=True)["dry_run"] is True
    assert cache_domains.gc_invalid(dry_run=False)["dry_run"] is False


def test_normalize_dates_strips_timezone_from_iso_strings():
    out = util.normalize_dates(
        ["2026-01-01T00:00:00+08:00", "2026-01-02", "not-a-date"]
    )
    assert out.dt.tz is None
    assert out.iloc[0] == pd.Timestamp("2026-01-01")
    assert out.iloc[1] == pd.Timestamp("2026-01-02")
    assert pd.isna(out.iloc[2])


def test_slice_index_months_handles_tz_aware_string_dates():
    df = pd.DataFrame(
        {
            "date": [
                "2026-01-01T00:00:00+00:00",
                "2020-01-01T00:00:00+00:00",
            ],
            "close": [1.0, 2.0],
        }
    )
    out = prices._slice_index_months(df, 12)
    assert len(out) == 1
    assert out.iloc[0]["close"] == 1.0


# ---------------------------------------------------------------------------
# 存储/WebDAV/导入边界
# ---------------------------------------------------------------------------


def test_grouped_watchlist_merge_fills_empty_fields_from_later_group(tmp_path):
    p = tmp_path / "watchlist.json"
    p.write_text(
        json.dumps(
            {
                "watchlists": {
                    "核心": [
                        {"symbol": "AAPL", "upper_1": None, "note": ""}
                    ],
                    "观察": [{"symbol": "AAPL", "upper_1": 200, "note": "突破"}],
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    data = storage.load_watchlist(p)
    entry = data["watchlist"][0]
    assert entry["upper_1"] == 200
    assert entry["note"] == "突破"
    assert entry["lists"] == ["核心", "观察"]


def test_webdav_first_404_persists_remote_missing_state(monkeypatch, tmp_path):
    cfg = {
        "enabled": True,
        "url": "http://dav.test/",
        "files": ["portfolio.json"],
        "strict": False,
        "conflict": "keep-local",
        "poll_interval": 0,
    }
    saved = {}

    def _load_state(_cfg):
        return {"base_url": cfg["url"], "files": {}}

    def _save_state(_cfg, state):
        saved.clear()
        saved.update(state)

    monkeypatch.setattr(dav, "load_config", lambda: cfg)
    monkeypatch.setattr(dav, "enabled_for", lambda name, c: True)
    monkeypatch.setattr(dav, "_load_state", _load_state)
    monkeypatch.setattr(dav, "_save_state", _save_state)
    monkeypatch.setattr(dav, "_request", lambda *a, **k: (404, {}, b""))
    dav.reset_cache()
    result = dav.pull("portfolio.json", tmp_path / "portfolio.json")
    assert result["action"] == "remote-missing"
    st = saved["files"]["portfolio.json"]
    assert st["remote_missing"] is True and st["checked_at"] > 0


def test_webdav_strict_failure_backoff_keeps_raising(monkeypatch, tmp_path):
    cfg = {
        "enabled": True,
        "url": "http://dav.test/",
        "files": ["portfolio.json"],
        "strict": True,
        "conflict": "keep-local",
        "poll_interval": 0,
    }
    local = tmp_path / "portfolio.json"
    local.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(dav, "load_config", lambda: cfg)
    monkeypatch.setattr(dav, "enabled_for", lambda name, c: True)
    calls = {"n": 0}

    def _pull(*a, **k):
        calls["n"] += 1
        raise dav.WebDAVUnavailable("timeout")

    monkeypatch.setattr(dav, "pull", _pull)
    dav.reset_cache()
    with pytest.raises(dav.WebDAVUnavailable):
        dav.pull_if_enabled("portfolio.json", local, force=True)
    with pytest.raises(dav.WebDAVUnavailable):
        dav.pull_if_enabled("portfolio.json", local)
    assert calls["n"] == 1


def test_importer_apply_import_resolves_default_path_at_call_time(tmp_path):
    # conftest 已把 storage.PORTFOLIO_PATH 指向隔离目录; 不传路径必须写那里
    target = tmp_path / "isolated-portfolio.json"
    old = storage.PORTFOLIO_PATH
    storage.PORTFOLIO_PATH = target
    try:
        res = importer.apply_import([{"symbol": "AAPL", "quantity": 1}])
    finally:
        storage.PORTFOLIO_PATH = old
    assert res["written"] is True
    assert target.exists()
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["holdings"][0]["symbol"] == "AAPL"


# ---------------------------------------------------------------------------
# 基本面 / 财报 / 日历 / 导出边界
# ---------------------------------------------------------------------------


def test_fundamentals_both_unconfirmed_does_not_write_legacy_negative_row(
    monkeypatch,
):
    from tracker import eodhd

    monkeypatch.setattr(cache_mod, "CACHE_DB", cache_mod.CACHE_DB.parent / "fund.db")
    cache_mod._forget_ready()
    cache_mod._ensure_db()
    monkeypatch.setattr(eodhd, "fundamentals_mode", lambda cfg=None: "primary")
    monkeypatch.setattr(
        fundamentals, "_eodhd_metrics", lambda symbols: {s: {} for s in symbols}
    )
    calls = {"n": 0}

    def _flaky(symbols):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("yfinance down")
        return {s: {"book_value": 5.0, "market_cap": None} for s in symbols}

    monkeypatch.setattr(fundamentals, "_fund_metrics", _flaky)
    assert fundamentals.fetch_book_values(["AAPL"]) == {"AAPL": None}
    assert fundamentals.fetch_book_values(["AAPL"]) == {"AAPL": 5.0}
    assert calls["n"] == 2


def test_filings_disk_cache_hit_keeps_original_age(monkeypatch):
    filings.clear_cache()
    item = filings.Filing(
        "2025 年报", "2026-03-28", "https://x/1", "年度报告", "测试"
    )
    payload = filings._payload([item], 6)
    monkeypatch.setattr(
        filings.cache_mod, "get_json_cached", lambda key, ttl=None: payload
    )
    monkeypatch.setattr(
        filings.cache_mod, "json_cache_freshness", lambda keys: {keys[0]: 5 * 3600}
    )
    now = time.time()
    out = filings.fetch_filings("AAPL")
    assert out == [item]
    assert filings._cache["AAPL"][0] <= now - 4.9 * 3600
    filings.clear_cache()


def test_sec_submissions_tolerates_short_arrays():
    payload = {
        "filings": {
            "recent": {
                "form": ["10-K", "8-K"],
                "filingDate": ["2026-11-03"],
                "reportDate": ["2026-09-26"],
                "accessionNumber": ["0000320193-26-000026"],
                "primaryDocument": ["aapl-20260926.htm"],
                "primaryDocDescription": [""],
            }
        }
    }
    rows = filings_markets._us_rows_from_submissions("320193", payload)
    assert len(rows) == 2
    assert rows[1]["filing_date"] == ""
    assert rows[1]["report_url"] == ""


def test_events_cn_nan_text_not_rendered_as_nan():
    from tracker.events_cn import _cn_normalize_disclosure

    df = pd.DataFrame(
        [
            {
                "代码": "600519",
                "简称": float("nan"),
                "首次预约时间": "2026-04-20",
            }
        ]
    )
    evs = _cn_normalize_disclosure(df, "20261231")
    assert len(evs) == 1
    assert "name" not in evs[0]


def test_export_md_empty_view_still_outputs_issues():
    from tracker.cli.export import _export_md

    md = _export_md("USD", pd.DataFrame(), {}, ["AAPL: 行情缺失"])
    assert "无可用持仓数据" in md
    assert "## 数据问题" in md
    assert "- AAPL: 行情缺失" in md


def test_prune_health_events_cap_with_id_gaps(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setattr(cache_mod, "CACHE_DB", tmp_path / "h.db")
    cache_mod._forget_ready()
    cache_mod._ensure_db()
    con = sqlite3.connect(cache_mod.CACHE_DB)
    con.executemany(
        "INSERT INTO health_events (id, ts, kind, source, ok) VALUES (?,?,?,?,?)",
        [(1, 1.0, "quote", "x", 1), (2, 2.0, "quote", "x", 1),
         (3, 3.0, "quote", "x", 1), (100, 100.0, "quote", "x", 1)],
    )
    con.commit()
    con.close()
    cache_mod.prune_health_events(0, max_rows=2)
    events = cache_mod.get_health_events(0)
    assert [e["ts"] for e in events] == [3.0, 100.0]
