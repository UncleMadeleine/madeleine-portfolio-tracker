"""财经日历域测试: 纯函数 + 缓存 + 源链 (全部离线, 网络函数 monkeypatch)."""

from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from tracker import events
from tracker import events_cn_source
from tracker import events_global
from tracker import events_longport
from tracker.events import (
    _cn_code_to_yahoo,
    _cn_normalize_disclosure,
    _month_starts,
    _pick_cn_scheduled_row,
    _to_date,
    _window_rows,
    _yf_calendar_rows,
    cn_dividend_periods_for_window,
    cn_periods_for_window,
    fetch_calendar,
    normalize_longport_event,
    window_from_months,
)


@pytest.fixture
def no_network_calendar(monkeypatch):
    """断网兜底双保险: events 的网络入口全部 patch 成可控假源.

    连 akshare 的整批函数一起 patch —— cn 缓存 (_fetch_cn_period) 与单票
    g: 缓存的真实读写路径保留可测, 网络函数被替换。事件日期与报表期按
    「当前窗口」动态生成, 不依赖测试运行月份。
    """
    import pandas as pd

    calls = {"global": [], "cn": []}
    w_start, w_end = window_from_months(2)
    yf_date = w_start + timedelta(days=10)
    cn_date = w_start + timedelta(days=20)
    cn_target_period = cn_periods_for_window(w_start, w_end)[-1]

    def fake_yf_rows(symbol):
        calls["global"].append(symbol)
        if symbol == "AAPL":
            return [
                {
                    "type": "earnings",
                    "date": yf_date,
                    "date_status": "estimate",
                    "note": "EPS 估计 ~1.98",
                }
            ]
        return []

    cn_df = pd.DataFrame(
        [
            {
                "序号": 1,
                "股票代码": "600519",
                "股票简称": "贵州茅台",
                "首次预约时间": cn_date.isoformat(),
                "一次变更日期": "NaT",
                "二次变更日期": "NaT",
                "三次变更日期": "NaT",
                "实际披露时间": "NaT",
            }
        ]
    )
    empty_df = pd.DataFrame()

    def fake_yysj(symbol, date):
        calls["cn"].append((symbol, date))
        # 沪深A股 → 茅台行 (只在本窗口最后一个报表期); 京市A股/其余期 → 空表
        return cn_df if symbol == "沪深A股" and date == cn_target_period else empty_df

    def fake_fhps(date):
        calls["cn"].append(("fhps", date))
        return empty_df

    monkeypatch.setattr(events_global, "_yf_calendar_rows", fake_yf_rows)
    monkeypatch.setattr("akshare.stock_yysj_em", fake_yysj)
    monkeypatch.setattr("akshare.stock_fhps_em", fake_fhps)
    # events_cn_source 只用 date.today() 过滤「尚未结束的季度」: 真实运行到
    # 12 月时, 窗口最后一个报表期 (20261231) 还没到期末, 会被过滤掉, 夹具
    # 假数据就永远命中不了。把该模块的「今天」固定为窗口结束日, 让夹具
    # 按窗口动态生成的报表期在该窗口内视为已到期; 不改变生产逻辑。
    monkeypatch.setattr(
        events_cn_source, "date", SimpleNamespace(today=lambda: w_end)
    )
    return calls


# ---------------------------------------------------------------------------
# 窗口 / 报表期 (纯函数)
# ---------------------------------------------------------------------------


class TestWindow:
    def test_two_months_current_plus_next(self):
        s, e = window_from_months(2, date(2026, 10, 22))
        assert (s, e) == (date(2026, 10, 1), date(2026, 11, 30))

    def test_one_month_end_of_year(self):
        s, e = window_from_months(1, date(2026, 12, 3))
        assert (s, e) == (date(2026, 12, 1), date(2026, 12, 31))

    def test_three_months(self):
        s, e = window_from_months(3, date(2026, 11, 1))
        assert (s, e) == (date(2026, 11, 1), date(2027, 1, 31))


class TestCnPeriods:
    def test_oct_window_skips_already_disclosed_quarter(self):
        """10 月窗口只需 Q3: Q2 (截止 8/31) 的披露早已结束, 不再整批请求."""
        ps = cn_periods_for_window(date(2026, 10, 1), date(2026, 11, 30))
        assert ps == ["20260930"]

    def test_no_future_period_beyond_window(self):
        # 年报期 (20261231) 披露必在其后, 窗口 Oct-Nov 不应包含
        ps = cn_periods_for_window(date(2026, 10, 1), date(2026, 11, 30))
        assert "20261231" not in ps

    def test_window_ending_on_quarter_end_skips_that_period(self):
        """窗口恰好在期末结束: 该期披露只能在期后, 不可能命中本窗口."""
        ps = cn_periods_for_window(date(2026, 11, 1), date(2026, 12, 31))
        assert ps == ["20260930"]
        # 分红实施日同样晚于期末, 12/31 这一期无需请求
        assert "20261231" not in cn_dividend_periods_for_window(
            date(2026, 11, 1), date(2026, 12, 31)
        )

    def test_january_window_includes_current_year_end(self):
        ps = cn_periods_for_window(date(2027, 1, 1), date(2027, 2, 28))
        assert "20261231" in ps

    def test_dividend_window_looks_back_further(self):
        """分红实施日可远晚于报告期末: 15 个月回看覆盖上一年的年报期."""
        ps = cn_dividend_periods_for_window(date(2026, 10, 1), date(2026, 11, 30))
        assert ps == ["20250930", "20251231", "20260331", "20260630", "20260930"]
        # 预约披露仍用 130 天口径: 不能把老报告期也拉进来 (避免无谓请求)
        assert "20251231" not in cn_periods_for_window(
            date(2026, 10, 1), date(2026, 11, 30)
        )


class TestDirtyCacheRows:
    def test_window_rows_skips_row_without_type(self):
        rows = events._window_rows(
            [{"date": "2026-11-10", "source": "yfinance"}],
            date(2026, 11, 1),
            date(2026, 11, 30),
        )
        assert rows == []

    def test_fetch_calendar_ignores_dirty_global_row(self, monkeypatch):
        """缺 type 的缓存/上游行不能触发排序阶段 KeyError 弄挂整张日历."""
        monkeypatch.setattr(
            events_global,
            "_yf_calendar_rows",
            lambda s: [{"date": "2026-11-10", "source": "yfinance"}],
        )
        r = fetch_calendar(["AAPL"], months=2, refresh=True)
        assert r["events"] == []


    def test_future_cn_period_is_not_requested(self, monkeypatch):
        """窗口包含尚未结束的季度时, 不能拿未来报表期去问东财 (必失败)."""
        import pandas as pd

        today = date.today()
        start = date(today.year + 1, 12, 1)
        end = date(today.year + 2, 1, 31)
        calls: list[str] = []

        def fake_yysj(symbol, date):
            calls.append(date)
            return pd.DataFrame()

        def fake_fhps(date):
            calls.append(date)
            return pd.DataFrame()

        monkeypatch.setattr("akshare.stock_yysj_em", fake_yysj)
        monkeypatch.setattr("akshare.stock_fhps_em", fake_fhps)
        fetch_calendar(["600519.SS"], start=start, end=end, refresh=True)
        assert all(c <= today.strftime("%Y%m%d") for c in calls)


    def test_dividend_note_skips_zero_cash_component(self):
        import pandas as pd

        from tracker.events import _cn_normalize_fhps

        df = pd.DataFrame(
            [
                {
                    "代码": "600519",
                    "名称": "贵州茅台",
                    "现金分红-现金分红比例": 0.0,
                    "送转股份-送转总比例": 10.0,
                    "股权登记日": "2026-11-10",
                    "除权除息日": "2026-11-11",
                    "方案进度": "实施分配",
                }
            ]
        )
        evs = _cn_normalize_fhps(df)
        assert evs
        assert all("现金分红" not in (e.get("note") or "") for e in evs)
        assert all("送转" in (e.get("note") or "") for e in evs)


class TestMonthSlices:
    def test_two_months(self):
        segs = _month_starts(date(2026, 10, 22), date(2026, 12, 15))
        assert segs[0] == (date(2026, 10, 22), date(2026, 10, 31))
        assert segs[1] == (date(2026, 11, 1), date(2026, 11, 30))
        assert segs[2] == (date(2026, 12, 1), date(2026, 12, 15))


# ---------------------------------------------------------------------------
# cn 域归一化
# ---------------------------------------------------------------------------


def _make_series(**kwargs):
    import pandas as pd

    return pd.Series({"股票代码": None, **kwargs})


class TestCnCode:
    def test_sh(self):
        assert _cn_code_to_yahoo("600519") == "600519.SS"

    def test_sz(self):
        assert _cn_code_to_yahoo("000001") == "000001.SZ"
        assert _cn_code_to_yahoo("300001") == "300001.SZ"

    def test_bj(self):
        assert _cn_code_to_yahoo("830799") == "830799.BJ"
        assert _cn_code_to_yahoo("430047") == "430047.BJ"
        assert _cn_code_to_yahoo("920002") == "920002.BJ"

    def test_b_shares(self):
        assert _cn_code_to_yahoo("900902") == "900902.SS"
        assert _cn_code_to_yahoo("200012") == "200012.SZ"

    def test_non_code(self):
        assert _cn_code_to_yahoo("abc") is None
        assert _cn_code_to_yahoo("") is None
        assert _cn_code_to_yahoo("12345") is None


class TestScheduledRow:
    def test_first_scheduled_only(self):
        d, status, chain = _pick_cn_scheduled_row(
            _make_series(
                首次预约时间="2026-10-31", 实际披露时间="NaT"
            )
        )
        assert (d, status, chain) == (date(2026, 10, 31), "planned", 0)

    def test_change_overrides_first(self):
        d, status, chain = _pick_cn_scheduled_row(
            _make_series(
                首次预约时间="2026-10-31",
                一次变更日期="2026-11-03",
                实际披露时间="NaT",
            )
        )
        assert (d, status, chain) == (date(2026, 11, 3), "changed", 1)

    def test_actual_wins(self):
        d, status, chain = _pick_cn_scheduled_row(
            _make_series(
                首次预约时间="2026-10-31",
                实际披露时间="2026-10-28",
            )
        )
        assert (d, status) == (date(2026, 10, 28), "actual")


class TestDiscloseNormalize:
    def test_rows_normalized(self):
        import pandas as pd

        df = pd.DataFrame(
            [
                {
                    "序号": 1,
                    "股票代码": "600519",
                    "股票简称": "贵州茅台",
                    "首次预约时间": "2026-10-31",
                    "一次变更日期": "NaT",
                    "二次变更日期": "NaT",
                    "三次变更日期": "NaT",
                    "实际披露时间": "NaT",
                },
                {
                    "序号": 2,
                    "股票代码": "999999",  # 非法形态跳过
                    "股票简称": "幻影",
                    "首次预约时间": "2026-10-31",
                    "实际披露时间": "NaT",
                },
            ]
        )
        evs = _cn_normalize_disclosure(df, "20260930")
        assert len(evs) == 1
        assert evs[0]["symbol"] == "600519.SS"
        assert evs[0]["name"] == "贵州茅台"
        assert evs[0]["date"] == "2026-10-31"
        assert evs[0]["date_status"] == "planned"

    def test_nat_dates_dropped(self):
        import pandas as pd

        df = pd.DataFrame(
            [
                {
                    "股票代码": "600519",
                    "股票简称": "x",
                    "首次预约时间": pd.NaT,
                    "实际披露时间": pd.NaT,
                }
            ]
        )
        assert _cn_normalize_disclosure(df, "20260930") == []


# ---------------------------------------------------------------------------
# global 域: yfinance calendar 行 → 窗口
# ---------------------------------------------------------------------------


class TestYfRowsAndWindow:
    def _cal_rows(self, monkeypatch, cal):
        monkeypatch.setattr(
            "yfinance.Ticker", lambda symbol: type("T", (), {"calendar": cal})
        )
        return _yf_calendar_rows("AAPL")

    def test_parse_dates_list(self, monkeypatch):
        rows = self._cal_rows(
            monkeypatch,
            {
                "Earnings Date": [date(2026, 11, 3)],
                "Earnings Average": 1.9819,
                "Ex-Dividend Date": "2026-08-10",
            },
        )
        types = {r["type"]: r for r in rows}
        assert types["earnings"]["date"] == date(2026, 11, 3)
        assert "EPS 估计 ~1.98" in types["earnings"]["note"]
        assert types["ex_dividend"]["date"] == date(2026, 8, 10)

    def test_empty_calendar(self, monkeypatch):
        rows = self._cal_rows(monkeypatch, None)
        assert rows == []
        rows = self._cal_rows(monkeypatch, {})
        assert rows == []

    def test_window_filter(self):
        evs = [
            {"type": "earnings", "date": date(2026, 11, 3), "source": "yfinance"},
            {"type": "earnings", "date": date(2025, 1, 1), "source": "yfinance"},
        ]
        picked = _window_rows(
            evs, date(2026, 10, 1), date(2026, 11, 30), source="yfinance"
        )
        assert len(picked) == 1
        assert picked[0].get("symbol") is None  # _window_rows 不注 symbol (调用方注)
        assert picked[0]["date"] == date(2026, 11, 3)


# ---------------------------------------------------------------------------
# longport 归一化 / 市场轴
# ---------------------------------------------------------------------------


class TestLongportNormalize:
    class _Kv:
        def __init__(self, k, v):
            self.key = k
            self.value = v

    class _Info:
        symbol = "0700.HK"
        content = "Q3 业绩"
        counter_name = "腾讯控股"
        date = "2026.11.18"
        data_kv = None
        star = 2

    def test_maps_and_fields(self):
        ev = normalize_longport_event(self._Info(), "Report")
        assert ev["symbol"] == "0700.HK"
        assert ev["date"] == "2026-11-18"
        assert ev["type"] == "earnings"
        assert ev["note"] == "Q3 业绩; ★★"

    def test_unmapped_symbol(self):
        class Info(self._Info):
            symbol = "30.5.10"

        assert normalize_longport_event(Info(), "Dividend") is None

    def test_dividend_date_type_mapping(self):
        """长桥 Dividend 的除净/派息/登记日不能一律标成除权除息."""

        class Info(self._Info):
            date_type = "派息日"
            content = ""
            star = 0

        ev = normalize_longport_event(Info(), "Dividend")
        assert ev["type"] == "dividend"
        assert ev["note"] == "派息日"

        class Record(Info):
            date_type = "股权登记日"

        assert normalize_longport_event(Record(), "Dividend")["type"] == "record_date"

        class ExDiv(Info):
            date_type = "除净日"

        assert normalize_longport_event(ExDiv(), "Dividend")["type"] == "ex_dividend"

    def test_market_axis(self):
        assert events._lp_market_axis("AAPL") == "US"
        assert events._lp_market_axis("0700.HK") == "HK"
        assert events._lp_market_axis("600519.SS") == "SH"
        assert events._lp_market_axis("000001.SZ") == "SZ"
        assert events._lp_market_axis("SAP.DE") is None


# ---------------------------------------------------------------------------
# 顶层面板 fetch_calendar (离线假源)
# ---------------------------------------------------------------------------


class TestFetchCalendar:
    def test_global_and_cn_merge(self, no_network_calendar):
        w_start, w_end = window_from_months(2)
        r = fetch_calendar(
            ["AAPL", "600519.SS"], months=2, names={"AAPL": "苹果公司"}
        )
        syms = {e["symbol"] for e in r["events"]}
        assert {"AAPL", "600519.SS"} <= syms
        by = {e["symbol"]: e for e in r["events"]}
        assert by["AAPL"]["date"] == (w_start + timedelta(days=10)).isoformat()
        assert by["AAPL"]["source"] == "yfinance"
        assert by["AAPL"]["name"] == "苹果公司"  # names 参数补齐
        assert by["600519.SS"]["source"] == "akshare_em"
        assert by["600519.SS"]["name"] == "贵州茅台"
        assert r["window"]["start"] == w_start.isoformat()
        assert r["window"]["end"] == w_end.isoformat()
        assert r["sources"] == {"yfinance": 1, "akshare_em": 1}

    def test_skips_crypto_index(self, no_network_calendar):
        r = fetch_calendar(["AAPL", "BTC-USD", "IX.DXY"], months=2)
        assert {e["symbol"] for e in r["events"]} == {"AAPL"}

    def test_uses_cn_cache_second_call(self, no_network_calendar, monkeypatch):
        fetch_calendar(["600519.SS"], months=2)
        n_first = len(no_network_calendar["cn"])
        assert n_first >= 3  # 沪深/京市/分红至少各出过一次网络调用
        # 第二次: cn 整批缓存命中, 网络函数 (akshare) 不再被调
        monkeypatch.setattr(
            "akshare.stock_yysj_em",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("cache miss")),
        )
        monkeypatch.setattr(
            "akshare.stock_fhps_em",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("cache miss")),
        )
        r = fetch_calendar(["600519.SS"], months=2)
        assert len(no_network_calendar["cn"]) == n_first
        assert any(e["symbol"] == "600519.SS" for e in r["events"])

    def test_cn_skips_irrelevant_board(self, no_network_calendar):
        """自选只有沪深代码时不再白拉京市板块整批数据."""
        fetch_calendar(["600519.SS"], months=2, refresh=True)
        boards = {
            call[0]
            for call in no_network_calendar["cn"]
            if isinstance(call, tuple) and call[0] != "fhps"
        }
        assert "沪深A股" in boards
        assert "京市A股" not in boards

    def test_cn_bj_only_skips_hushen_board(self, no_network_calendar):
        fetch_calendar(["830799.BJ"], months=2, refresh=True)
        boards = {
            call[0]
            for call in no_network_calendar["cn"]
            if isinstance(call, tuple) and call[0] != "fhps"
        }
        assert "京市A股" in boards
        assert "沪深A股" not in boards

    def test_global_fetch_runs_concurrently(self, monkeypatch):
        """几百只自选冷启动不能逐只串行 (2 分钟级 → 线程池并发)."""
        import threading
        import time

        active = 0
        peak = 0
        threads: set[int] = set()
        lock = threading.Lock()

        def fake(symbol):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                threads.add(threading.get_ident())
            time.sleep(0.05)
            with lock:
                active -= 1
            return []

        monkeypatch.setattr(events_global, "_yf_calendar_rows", fake)
        monkeypatch.setattr(events_global, "_YF_PAUSE", 0)
        fetch_calendar([f"TST{i}" for i in range(12)], months=2, refresh=True)
        assert peak > 1
        assert len(threads) > 1

    def test_cn_fetch_runs_concurrently(self, monkeypatch):
        """沪深/京市/分红/多报表期彼此独立, 冷启动应并发取数."""
        import threading
        import time

        import pandas as pd

        active = 0
        peak = 0
        lock = threading.Lock()

        def fake_ak(**kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return pd.DataFrame()

        monkeypatch.setattr(
            "akshare.stock_yysj_em",
            lambda symbol, date: fake_ak(),
        )
        monkeypatch.setattr("akshare.stock_fhps_em", lambda date: fake_ak())
        fetch_calendar(["600519.SS"], months=2, refresh=True)
        assert peak > 1

    def test_global_failure_isolated(self, monkeypatch):
        """并发取数时单票失败只记 issue, 不拖丢同批其它代码."""
        monkeypatch.setattr(events_global, "_YF_PAUSE", 0)

        def fake(symbol):
            if symbol == "BAD":
                raise RuntimeError("boom")
            return []

        monkeypatch.setattr(events_global, "_yf_calendar_rows", fake)
        r = fetch_calendar(["BAD", "GOOD"], months=2, refresh=True)
        assert any("BAD" in issue for issue in r["issues"])
        assert "GOOD" not in " ".join(r["issues"])

    def test_global_negative_cache(self, no_network_calendar, monkeypatch):
        monkeypatch.setattr(events_global, "_YF_PAUSE", 0)
        # 未收录符号: 空载荷落库 (负缓存), 第二次不再走网络
        fetch_calendar(["UNKNOWN_OK"], months=2)
        n_first = len(no_network_calendar["global"])
        monkeypatch.setattr(
            events_global,
            "_yf_calendar_rows",
            lambda s: (_ for _ in ()).throw(AssertionError("negative cache miss")),
        )
        r = fetch_calendar(["UNKNOWN_OK"], months=2)
        assert r["events"] == []
        assert len(no_network_calendar["global"]) == n_first

    def test_old_period_dividend_in_window(self, no_network_calendar, monkeypatch):
        """老报告期的分红在窗口内实施时不能漏 (15 个月回看)."""
        import pandas as pd

        w_start, w_end = window_from_months(2)
        earn_periods = cn_periods_for_window(w_start, w_end)
        extra = [
            p
            for p in cn_dividend_periods_for_window(w_start, w_end)
            if p not in earn_periods
        ]
        assert extra, "分红回看应覆盖预约披露之外的老报告期"
        old_period = extra[0]
        df = pd.DataFrame(
            [
                {
                    "代码": "600519",
                    "名称": "贵州茅台",
                    "现金分红-现金分红比例": 10.0,
                    "送转股份-送转总比例": 0.0,
                    "股权登记日": w_start + timedelta(days=1),
                    "除权除息日": w_start + timedelta(days=2),
                    "方案进度": "实施分配",
                }
            ]
        )
        calls: list[str] = []

        def fake_fhps(date):
            calls.append(date)
            return df if date == old_period else pd.DataFrame()

        monkeypatch.setattr("akshare.stock_fhps_em", fake_fhps)
        r = fetch_calendar(["600519.SS"], months=2, refresh=True)
        assert old_period in calls
        types = {e["type"] for e in r["events"] if e["symbol"] == "600519.SS"}
        assert {"record_date", "ex_dividend"} <= types
        note = next(
            e["note"] for e in r["events"] if e["symbol"] == "600519.SS"
        )
        assert "元/10股" in note

    def test_to_date_nat_is_none(self):
        import pandas as pd

        assert _to_date(pd.NaT) is None

    def test_nat_row_does_not_break_fetch(self, monkeypatch):
        """脏 NaT 行只应被丢弃, 不能把整批 fetch_calendar 抛掉."""
        import pandas as pd

        monkeypatch.setattr(
            events_global,
            "_yf_calendar_rows",
            lambda s: [{"type": "earnings", "date": pd.NaT}],
        )
        r = fetch_calendar(["AAPL"], refresh=True)
        assert r["events"] == []

    def test_start_only_window(self, no_network_calendar):
        r = fetch_calendar(
            ["AAPL"], start=date(2026, 12, 15), months=2, refresh=True
        )
        assert r["window"]["start"] == "2026-12-15"
        assert r["window"]["end"] == "2027-01-31"

    def test_end_only_window(self, no_network_calendar):
        r = fetch_calendar(["AAPL"], end=date(2027, 1, 31), months=2, refresh=True)
        assert r["window"]["start"] == "2027-01-01"
        assert r["window"]["end"] == "2027-01-31"

    def test_inverted_window_raises(self, no_network_calendar):
        with pytest.raises(ValueError):
            fetch_calendar(
                ["AAPL"], start=date(2027, 2, 1), end=date(2027, 1, 1)
            )


class TestLongportFallback:
    def test_global_fallback_when_no_events(self, no_network_calendar, monkeypatch):
        lp_calls = {}

        def fake_lp(symbols, start, end, cfg=None, refresh=False):
            lp_calls["syms"] = sorted(symbols)
            return {"ZZZ-US": []}, None

        monkeypatch.setattr(events_longport, "_fetch_longport_events", fake_lp)
        stored_yf = events_global._yf_calendar_rows
        monkeypatch.setattr(events_global, "_yf_calendar_rows", lambda s: [])

        r = fetch_calendar(["NOEARNINGS"], months=2, use_longport=True)
        # 只对 US/HK 可兜底的代码调用长桥
        assert lp_calls["syms"] == ["NOEARNINGS"]
        assert r["events"] == []
        # use_longport 关闭时不调兜底
        lp_calls.clear()
        monkeypatch.setattr(events_longport, "_fetch_longport_events", fake_lp)
        r2 = fetch_calendar(["NOEARNINGS"], months=2, use_longport=False)
        assert "syms" not in lp_calls
        del stored_yf, r, r2

    def test_cn_partial_missing_uses_longport(
        self, no_network_calendar, monkeypatch
    ):
        """有 A 股事件时, 缺事件的那只仍要按标的走长桥兜底."""
        calls = {}

        def fake_lp(symbols, start, end, cfg=None, refresh=False):
            calls["syms"] = sorted(symbols)
            return {s: [] for s in symbols}, None

        monkeypatch.setattr(events_longport, "_fetch_longport_events", fake_lp)
        fetch_calendar(["600519.SS", "000001.SZ"], months=2, use_longport=True)
        # 600519 有 akshare 事件; 000001 没有 → 只兜底后者
        assert calls["syms"] == ["000001.SZ"]


# ---------------------------------------------------------------------------
# 杂项: 完整 fetch → json 序列化 (CLI --json 路径)
# ---------------------------------------------------------------------------


def test_json_serializable(no_network_calendar):
    import json

    r = events.fetch_calendar(["AAPL", "600519.SS"], months=2)
    json.dumps(r, ensure_ascii=False)  # 不抛 TypeError 即通过


def test_storage_paths_untouched():
    # 数据目录隔离由 conftest 保证; 这里确认常量指向隔离路径 (防误写真实数据)
    from tracker.storage import PORTFOLIO_PATH

    assert "tracker-home" in str(PORTFOLIO_PATH) or "tmp" in str(PORTFOLIO_PATH)


# ---------------------------------------------------------------------------
# 整批缓存 TTL / 失败不落负缓存 (回归: 整批缓存曾无 TTL, 一次失败被固化 6h)
# ---------------------------------------------------------------------------


def _age_calendar_row(key: str, age_seconds: float) -> None:
    """把日历缓存行的 fetched_at 改成 age_seconds 之前 (模拟过期)."""
    import sqlite3
    import time

    from tracker import cache as cache_mod

    with sqlite3.connect(cache_mod.CACHE_DB) as con:
        cur = con.execute(
            "UPDATE calendar_cache SET fetched_at=? WHERE key=?",
            (time.time() - age_seconds, key),
        )
        assert cur.rowcount == 1, f"缓存行不存在: {key}"
        con.commit()


class TestBatchCacheTTL:
    @staticmethod
    def _keys() -> tuple[str, str, str, str]:
        """当前窗口最后一个报表期及其缓存键.

        不能写死报表期: 夹具的假 akshare 只在「当前窗口最后一个报表期」
        返回数据, 跨月/跨季后写死的旧报表期会让回源断言失效。
        """
        period = cn_periods_for_window(*window_from_months(2))[-1]
        return (
            period,
            f"cn:yysj:{period}:沪深A股",
            f"cn:yysj:{period}:京市A股",
            f"cn:fhps:{period}",
        )

    def test_cn_period_cache_expires_after_ttl(
        self, monkeypatch, no_network_calendar
    ):
        """cn 板块缓存超过 6h 必须回源, 不能永久命中旧表."""
        from tracker import cache as cache_mod

        period, sh, bj, fhps = self._keys()
        cache_mod.set_calendar_row(
            sh,
            [{"symbol": "600519.SS", "type": "earnings", "date": "2026-10-31"}],
        )
        cache_mod.set_calendar_row(bj, [])
        cache_mod.set_calendar_row(fhps, [])
        _age_calendar_row(sh, events.CAL_TTL + 1)
        before = len(no_network_calendar["cn"])
        data, issues = events._fetch_cn_period(period, refresh=False)
        # 只有过期的沪深板回源, 京市/分红板仍命中缓存
        assert len(no_network_calendar["cn"]) == before + 1
        assert issues == []
        assert any(e["symbol"] == "600519.SS" for e in data["events"])

    def test_cn_dirty_cache_row_without_symbol_is_skipped(self, no_network_calendar):
        """缓存载荷里缺 symbol 的脏行只跳过, 不能让日历首屏 KeyError."""
        from tracker import cache as cache_mod

        start, end = window_from_months(2)
        periods = cn_periods_for_window(start, end)
        for period in periods:
            cache_mod.set_calendar_row(f"cn:yysj:{period}:沪深A股", [])
            cache_mod.set_calendar_row(f"cn:fhps:{period}", [])
        for period in cn_dividend_periods_for_window(start, end):
            cache_mod.set_calendar_row(f"cn:fhps:{period}", [])
        cache_mod.set_calendar_row(
            f"cn:yysj:{periods[-1]}:沪深A股",
            [{"type": "earnings", "date": (start + timedelta(days=10)).isoformat()}],
        )
        evs, _issues, _names, _meta = events._fetch_cn_events(
            {"600519.SS"}, start, end, False, cache_only=True
        )
        assert evs == []

    def test_cn_period_fresh_cache_hits(self, no_network_calendar):
        """TTL 内的板块缓存仍应零请求命中 (回归不把 TTL 做成永远回源)."""
        from tracker import cache as cache_mod

        period, sh, bj, fhps = self._keys()
        cache_mod.set_calendar_row(
            sh,
            [{"symbol": "600519.SS", "type": "earnings", "date": "2026-10-31"}],
        )
        cache_mod.set_calendar_row(bj, [])
        cache_mod.set_calendar_row(fhps, [])
        before = len(no_network_calendar["cn"])
        data, issues = events._fetch_cn_period(period, refresh=False)
        assert len(no_network_calendar["cn"]) == before
        assert issues == []
        assert data["events"][0]["symbol"] == "600519.SS"

    def test_cn_period_all_sources_failed_not_cached(self, monkeypatch):
        """akshare 全部失败时不得把空结果写进缓存 (否则故障被固化 6h)."""

        def boom(*a, **kw):
            raise OSError("offline")

        monkeypatch.setattr("akshare.stock_yysj_em", boom)
        monkeypatch.setattr("akshare.stock_fhps_em", boom)
        from tracker import cache as cache_mod

        data, issues = events._fetch_cn_period("20261231", refresh=False)
        assert data["events"] == []
        assert len(issues) == 3  # 沪深/京市/分红三条失败注记
        for key in (
            "cn:yysj:20261231:沪深A股",
            "cn:yysj:20261231:京市A股",
            "cn:fhps:20261231",
        ):
            assert cache_mod.get_calendar_row(key) is None
        # 第二次调用必须重试而不是命中空负缓存
        _, issues2 = events._fetch_cn_period("20261231", refresh=False)
        assert len(issues2) == 3

    def test_cn_partial_board_failure_not_cached(self, monkeypatch):
        """单板失败只丢该板缓存, 另一板成功结果照常缓存/复用."""
        import pandas as pd

        from tracker import cache as cache_mod

        def fake_yysj(symbol, date):
            if symbol == "京市A股":
                raise OSError("offline")
            return pd.DataFrame()

        monkeypatch.setattr("akshare.stock_yysj_em", fake_yysj)
        monkeypatch.setattr("akshare.stock_fhps_em", lambda date: pd.DataFrame())
        _, issues = events._fetch_cn_period("20190331", refresh=False)
        assert len(issues) == 1 and "京市A股" in issues[0]
        assert cache_mod.get_calendar_row("cn:yysj:20190331:沪深A股") is not None
        assert cache_mod.get_calendar_row("cn:yysj:20190331:京市A股") is None
        assert cache_mod.get_calendar_row("cn:fhps:20190331") is not None


class _LpInfo:
    def __init__(self, symbol: str, d: str):
        self.symbol = symbol
        self.date = d
        self.content = ""
        self.counter_name = ""
        self.data_kv = []
        self.star = 0


class _LpGroup:
    def __init__(self, infos):
        self.infos = infos


class _LpResp:
    def __init__(self, infos, next_date=""):
        self.list = [_LpGroup(infos)]
        self.next_date = next_date


class _LpApi:
    def __init__(self, infos, next_date=""):
        self._infos = infos
        self._next = next_date
        self.calls = 0

    def finance_calendar(self, category, cursor, end, market):
        self.calls += 1
        return _LpResp(self._infos, self._next)


class TestCalendarStaleWhileRevalidate:
    """cache_only 探针 + stale_ok: 首屏先渲染旧日历, 后台再刷新。"""

    def test_cache_only_returns_none_without_cache(self):
        assert (
            events.fetch_calendar(
                ["AAPL"], months=2, stale_ok=True, cache_only=True
            )
            is None
        )

    def test_cache_only_fresh_global_row(self):
        from tracker import cache as cache_mod

        w_start, _w_end = window_from_months(2)
        ev_date = (w_start + timedelta(days=10)).isoformat()
        cache_mod.set_calendar_row(
            "g:AAPL",
            [
                {
                    "type": "earnings",
                    "date": ev_date,
                    "date_status": "estimate",
                }
            ],
        )

        def boom(_symbol):
            raise AssertionError("cache_only 不应发网络")

        old = events_global._yf_calendar_rows
        events_global._yf_calendar_rows = boom
        try:
            r = events.fetch_calendar(
                ["AAPL"], months=2, stale_ok=True, cache_only=True
            )
        finally:
            events_global._yf_calendar_rows = old
        assert r is not None
        assert [e["symbol"] for e in r["events"]] == ["AAPL"]
        assert r["cache"] == {
            "used": True,
            "stale": False,
            "stale_age": 0.0,
            "partial": False,
        }

    def test_cache_only_stale_row_renders_and_flags_stale(self):
        from tracker import cache as cache_mod

        w_start, _w_end = window_from_months(2)
        ev_date = (w_start + timedelta(days=10)).isoformat()
        cache_mod.set_calendar_row(
            "g:AAPL",
            [{"type": "earnings", "date": ev_date, "date_status": "estimate"}],
        )
        _age_calendar_row("g:AAPL", events.CAL_TTL + 60)
        r = events.fetch_calendar(
            ["AAPL"], months=2, stale_ok=True, cache_only=True
        )
        assert r is not None
        assert r["cache"]["used"] is True
        assert r["cache"]["stale"] is True
        assert r["cache"]["partial"] is False
        assert r["cache"]["stale_age"] >= events.CAL_TTL

    def test_cache_only_beyond_stale_window_is_miss(self):
        from tracker import cache as cache_mod

        w_start, _w_end = window_from_months(2)
        ev_date = (w_start + timedelta(days=10)).isoformat()
        cache_mod.set_calendar_row(
            "g:AAPL",
            [{"type": "earnings", "date": ev_date, "date_status": "estimate"}],
        )
        _age_calendar_row("g:AAPL", events.CAL_STALE_TTL + 60)
        assert (
            events.fetch_calendar(
                ["AAPL"], months=2, stale_ok=True, cache_only=True
            )
            is None
        )

    def test_cache_only_partial_when_one_key_missing(self, no_network_calendar):
        from tracker import cache as cache_mod

        w_start, _w_end = window_from_months(2)
        ev_date = (w_start + timedelta(days=10)).isoformat()
        cache_mod.set_calendar_row(
            "g:AAPL",
            [{"type": "earnings", "date": ev_date, "date_status": "estimate"}],
        )
        # MSFT 无缓存 → used (AAPL) 但 partial
        r = events.fetch_calendar(
            ["AAPL", "MSFT"], months=2, stale_ok=True, cache_only=True
        )
        assert r is not None
        assert r["cache"]["used"] is True
        assert r["cache"]["partial"] is True

    def test_cache_only_after_cn_fetch_is_complete(self, no_network_calendar):
        """cn 整批取数落盘后, 缓存探针应完整命中 (used=True, partial=False)."""
        first = events.fetch_calendar(["600519.SS"], months=2)
        assert first is not None
        r = events.fetch_calendar(
            ["600519.SS"], months=2, stale_ok=True, cache_only=True
        )
        assert r is not None
        assert r["cache"]["used"] is True
        assert r["cache"]["partial"] is False
        assert r["cache"]["stale"] is False
        assert any(e["symbol"] == "600519.SS" for e in r["events"])

    def test_progress_reports_plan_and_finishes(self, no_network_calendar, monkeypatch):
        monkeypatch.setattr(events_global, "_YF_PAUSE", 0)
        seen: list[tuple[int, int, str | None]] = []
        events.fetch_calendar(
            ["AAPL", "600519.SS"],
            months=2,
            refresh=True,
            progress=lambda d, t, label: seen.append((d, t, label)),
        )
        assert seen, "应至少回调一次进度"
        assert seen[-1][0] == seen[-1][1], "结束时 done 必须等于 total"
        assert any(label and "AAPL" in label for _, _, label in seen)
        # A股整批 (预约披露/分红) 与海外单票都参与同一个进度序列
        assert any(label and "沪深A股" in label for _, _, label in seen)

    def test_progress_callback_absent_does_not_change_result(self, no_network_calendar):
        a = events.fetch_calendar(["AAPL"], months=2)
        b = events.fetch_calendar(["AAPL"], months=2)
        assert a["events"] == b["events"]


class TestLongportBatchCache:
    _START = date(2026, 10, 1)
    _END = date(2026, 10, 31)
    _KEY = "lp:US:Report:2026-10"

    def test_lp_month_cache_expires_after_ttl(self, monkeypatch):
        """长桥整批缓存同样受 6h TTL 约束."""
        from tracker import cache as cache_mod

        cache_mod.set_calendar_row(
            self._KEY,
            [{"symbol": "AAPL", "type": "earnings", "date": "2026-10-09"}],
        )
        _age_calendar_row(self._KEY, events.CAL_TTL + 1)
        api = _LpApi([_LpInfo("MSFT.US", "2026.10.20")])
        monkeypatch.setattr(events_longport, "_lp_config_builder", lambda cfg=None: api)
        evs, err = events._fetch_lp_month_events(
            "US", "Report", self._START, self._END
        )
        assert err is None
        assert api.calls == 1
        assert [e["symbol"] for e in evs] == ["MSFT"]

    def test_lp_refresh_bypasses_cache(self, monkeypatch):
        """--refresh 必须穿透长桥整批缓存 (此前参数根本没有传进来)."""
        from tracker import cache as cache_mod

        cache_mod.set_calendar_row(
            self._KEY,
            [{"symbol": "AAPL", "type": "earnings", "date": "2026-10-09"}],
        )
        api = _LpApi([_LpInfo("MSFT.US", "2026.10.20")])
        monkeypatch.setattr(events_longport, "_lp_config_builder", lambda cfg=None: api)
        evs, err = events._fetch_lp_month_events(
            "US", "Report", self._START, self._END, refresh=True
        )
        assert err is None
        assert api.calls == 1
        assert [e["symbol"] for e in evs] == ["MSFT"]

    def test_lp_mid_month_cache_does_not_poison_month(self, monkeypatch):
        """月中窗口先取数时也必须缓存整月, 完整月窗口复用不能缺前半月."""
        api = _LpApi(
            [_LpInfo("AAPL.US", "2026.10.09"), _LpInfo("MSFT.US", "2026.10.20")]
        )
        monkeypatch.setattr(events_longport, "_lp_config_builder", lambda cfg=None: api)
        evs1, err1 = events._fetch_lp_month_events(
            "US", "Report", date(2026, 10, 15), self._END, refresh=True
        )
        assert err1 is None
        assert [e["symbol"] for e in evs1] == ["MSFT"]  # 分片裁掉前半月
        evs2, err2 = events._fetch_lp_month_events(
            "US", "Report", self._START, self._END
        )
        assert err2 is None
        assert api.calls == 1  # 整月缓存复用, 不重新请求
        assert {e["symbol"] for e in evs2} == {"AAPL", "MSFT"}

    def test_lp_pagination_stops_when_cursor_stuck(self, monkeypatch):
        """next_date 不前进时必须收尾, 不能死循环."""
        api = _LpApi([], next_date="2026-10-01")
        monkeypatch.setattr(events_longport, "_lp_config_builder", lambda cfg=None: api)
        evs, err = events._fetch_lp_month_events(
            "US", "Report", self._START, self._END, refresh=True
        )
        assert (evs, err) == ([], None)
        assert api.calls == 1


class TestLongportCalendarTruncation:
    def _info(self, sym, content="Q3"):
        return SimpleNamespace(
            symbol=sym,
            date="2026.11.05",
            date_type="盘前",
            content=content,
            counter_name="",
            data_kv=[],
            star=0,
        )

    def test_offset_fills_truncated_single_day_group(self, monkeypatch):
        """group.count > len(infos) 时当天被截断, 必须按 offset 分页补齐."""
        calls = []

        class _FakeCalendar:
            def finance_calendar(self, category, start, end, market=None, offset=None):
                calls.append((start, end, market, offset))
                if offset is None:
                    infos = [self._info("AAPL.US", "first")]
                    return SimpleNamespace(
                        list=[
                            SimpleNamespace(
                                date="2026-11-05", count=2, infos=infos
                            )
                        ],
                        next_date="",
                    )
                if offset == 1:
                    infos = [self._info("MSFT.US", "second")]
                    return SimpleNamespace(
                        list=[
                            SimpleNamespace(
                                date="2026-11-05", count=2, infos=infos
                            )
                        ],
                        next_date="",
                    )
                return SimpleNamespace(list=[], next_date="")

            def _info(self, sym, content):
                return SimpleNamespace(
                    symbol=sym,
                    date="2026.11.05",
                    date_type="盘前",
                    content=content,
                    counter_name="",
                    data_kv=[],
                    star=0,
                )

        fake_cal = _FakeCalendar()
        monkeypatch.setattr(
            events_longport, "_lp_config_builder", lambda cfg: fake_cal
        )
        from tracker import longport as lp_mod

        monkeypatch.setattr(
            lp_mod,
            "_sdk",
            lambda: SimpleNamespace(
                CalendarCategory=SimpleNamespace(
                    Report="Report", Dividend="Dividend"
                )
            ),
        )
        evs, err = events_longport._fetch_lp_month_events(
            "US",
            "Report",
            date(2026, 11, 1),
            date(2026, 11, 30),
            refresh=True,
        )
        assert err is None
        assert [e["symbol"] for e in evs] == ["AAPL", "MSFT"]
        assert calls[0] == ("2026-11-01", "2026-11-30", "US", None)
        assert ("2026-11-05", "2026-11-05", "US", 1) in calls

    def test_no_offset_when_group_not_truncated(self, monkeypatch):
        calls = []

        class _FakeCalendar:
            def finance_calendar(self, category, start, end, market=None, offset=None):
                calls.append(offset)
                return SimpleNamespace(
                    list=[
                        SimpleNamespace(
                            date="2026-11-05",
                            count=1,
                            infos=[
                                SimpleNamespace(
                                    symbol="AAPL.US",
                                    date="2026.11.05",
                                    date_type="盘前",
                                    content="ok",
                                    counter_name="",
                                    data_kv=[],
                                    star=0,
                                )
                            ],
                        )
                    ],
                    next_date="",
                )

        monkeypatch.setattr(
            events_longport, "_lp_config_builder", lambda cfg: _FakeCalendar()
        )
        from tracker import longport as lp_mod

        monkeypatch.setattr(
            lp_mod,
            "_sdk",
            lambda: SimpleNamespace(
                CalendarCategory=SimpleNamespace(
                    Report="Report", Dividend="Dividend"
                )
            ),
        )
        evs, err = events_longport._fetch_lp_month_events(
            "US",
            "Report",
            date(2026, 11, 1),
            date(2026, 11, 30),
            refresh=True,
        )
        assert err is None and len(evs) == 1
        assert calls == [None]
