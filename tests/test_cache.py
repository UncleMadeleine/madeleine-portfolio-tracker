"""缓存模块测试: 隔离的临时 DB, 不污染真实缓存."""

import os
import sqlite3
import time

import pandas as pd
import pytest

import tracker.cache as cache_mod
import tracker.providers.orchestration as orch
from tracker.cache import get_cached, set_cached
from tracker.prices import Quote
from tracker.symbols import parse


@pytest.fixture(autouse=True)
def _isolate_cache(monkeypatch, tmp_path):
    """每个测试用临时 DB 隔离."""
    db = tmp_path / "test_quotes_cache.db"
    monkeypatch.setattr("tracker.cache.CACHE_DB", db)
    import tracker.cache as cache_mod

    cache_mod._ensure_db()


class TestCache:
    def test_write_and_read(self):
        q1 = Quote(
            symbol="AAPL",
            name="Apple",
            price=150.0,
            prev_close=148.0,
            change_pct=1.35,
            currency="USD",
        )
        q2 = Quote(
            symbol="600519.SS",
            name="茅台",
            price=1500.0,
            prev_close=1490.0,
            change_pct=0.67,
            currency="CNY",
        )
        set_cached({"AAPL": q1, "600519.SS": q2})
        hits = get_cached(["AAPL", "600519.SS", "MISSING"])
        assert hits["AAPL"].price == 150.0
        assert hits["AAPL"].currency == "USD"
        assert hits["600519.SS"].price == 1500.0
        assert "MISSING" not in hits

    def test_invalid_currency_normalized_on_write(self):
        """数据源占位币种 "-" 落库前回退代码权威币种 (A股 → CNY)."""
        set_cached(
            {
                "600519.SS": Quote(
                    symbol="600519.SS",
                    name="茅台",
                    price=1500.0,
                    prev_close=None,
                    change_pct=None,
                    currency="-",
                )
            }
        )
        hits, _ = cache_mod.get_cached_with_age(["600519.SS"])
        assert hits["600519.SS"].currency == "CNY"

    def test_legacy_invalid_currency_normalized_on_read(self):
        """旧版本已写入的 currency='-' 行读取时也要纠正, 不能交给汇率链."""
        set_cached(
            {
                "600519.SS": Quote(
                    symbol="600519.SS",
                    name="茅台",
                    price=1500.0,
                    prev_close=None,
                    change_pct=None,
                    currency="CNY",
                )
            }
        )
        with sqlite3.connect(cache_mod.CACHE_DB) as con:
            con.execute(
                "UPDATE quotes SET currency='-' WHERE symbol='600519.SS'"
            )
            con.commit()
        hits, _ = cache_mod.get_cached_with_age(["600519.SS"])
        assert hits["600519.SS"].currency == "CNY"

    def test_cache_miss(self):
        hits = get_cached(["AAPL"])
        assert hits == {}

    def test_empty_input(self):
        assert get_cached([]) == {}
        set_cached({})  # should not error

    def test_ttl_expiration(self):
        q = Quote(
            symbol="AAPL",
            name="A",
            price=100.0,
            prev_close=99.0,
            change_pct=1.0,
            currency="USD",
        )
        set_cached({"AAPL": q})
        # 立即读取应命中
        assert "AAPL" in get_cached(["AAPL"], ttl=60)
        # 强制过期
        assert get_cached(["AAPL"], ttl=-1) == {}

    def test_overwrite_on_update(self):
        q1 = Quote(
            symbol="AAPL",
            name="Apple",
            price=100.0,
            prev_close=99.0,
            change_pct=1.0,
            currency="USD",
        )
        q2 = Quote(
            symbol="AAPL",
            name="Apple New",
            price=110.0,
            prev_close=108.0,
            change_pct=1.85,
            currency="USD",
        )
        set_cached({"AAPL": q1})
        set_cached({"AAPL": q2})
        hits = get_cached(["AAPL"])
        assert hits["AAPL"].price == 110.0
        assert hits["AAPL"].change_pct == 1.85

    def test_none_price_not_cached(self):
        """price <= 0 的 quote 不被写入."""
        import tracker.cache as cm

        # set_cached 过滤 price<=0; get_cached 也过滤, 双重保险
        import sqlite3

        db = cm.CACHE_DB
        with sqlite3.connect(db) as con:
            con.execute(
                "INSERT INTO quotes (symbol, name, price, prev_close, change_pct, currency, fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("TEST", "Test", -1.0, 0.0, 0.0, "USD", time.time()),
            )
            con.commit()
        assert get_cached(["TEST"]) == {}

    def test_set_cached_filters_bad_price(self):
        """set_cached 应过滤 price<=0 的脏数据."""
        bad = Quote(
            symbol="BAD",
            name="",
            price=-1.0,
            prev_close=None,
            change_pct=None,
            currency="USD",
        )
        set_cached({"BAD": bad})
        assert get_cached(["BAD"]) == {}

    def test_invalid_symbol_in_get_cached(self):
        hits = get_cached(["AAPL", "NOT_FOUND"])
        assert "NOT_FOUND" not in hits


class TestTtlJitter:
    """缓存 TTL 按 key 确定性抖动: 避免同批条目集中过期集中回源触发限流."""

    def test_effective_ttl_bounded_deterministic_and_spread(self):
        ttl = cache_mod.CACHE_TTL
        ratio = cache_mod.CACHE_TTL_JITTER_RATIO
        vals = [
            cache_mod.effective_ttl(f"quotes:S{i:04d}", ttl) for i in range(200)
        ]
        assert all(ttl * (1 - ratio) <= v <= ttl for v in vals)
        # 真正打散: 多个 key 的过期时刻分布在一个窗口内, 而不是同一个值
        assert len(set(vals)) > 100
        assert max(vals) - min(vals) > ttl * ratio * 0.5
        # 同一 key 稳定 (两次读盘判定一致)
        assert cache_mod.effective_ttl("quotes:AAPL", ttl) == (
            cache_mod.effective_ttl("quotes:AAPL", ttl)
        )
        # 非正 TTL (如 ttl=-1 强制 miss) 原样返回, 不改变既有语义
        assert cache_mod.effective_ttl("quotes:AAPL", -1) == -1
        assert cache_mod.effective_ttl("quotes:AAPL", 0) == 0

    def test_effective_ttl_stable_across_processes(self):
        """不能用内置 hash(): 不同 PYTHONHASHSEED 进程必须得到同一过期时刻."""
        import subprocess
        import sys

        code = (
            "from tracker.cache import effective_ttl; "
            "print(repr(effective_ttl('quotes:AAPL', 300)))"
        )
        outs = []
        for seed in ("1", "2"):
            proc = subprocess.run(
                [sys.executable, "-c", code],
                env={**os.environ, "PYTHONHASHSEED": seed},
                capture_output=True,
                text=True,
                check=True,
            )
            outs.append(proc.stdout.strip())
        assert outs[0] == outs[1]
        assert outs[0] == repr(cache_mod.effective_ttl("quotes:AAPL", 300))

    def test_effective_ttl_zero_ratio_disables_jitter(self, monkeypatch):
        monkeypatch.setattr(cache_mod, "CACHE_TTL_JITTER_RATIO", 0.0)
        assert cache_mod.effective_ttl("quotes:AAPL", 300) == 300

    @staticmethod
    def _middle_age(effs: dict[str, float]) -> float:
        """取过期时刻分布最大间隙的中点, 让测试断言远离边界抖动."""
        uniq = sorted(set(effs.values()))
        assert len(uniq) > 1, "抖动未生效: 所有 key 过期时刻完全相同"
        gap_i = max(
            range(len(uniq) - 1), key=lambda i: uniq[i + 1] - uniq[i]
        )
        return (uniq[gap_i] + uniq[gap_i + 1]) / 2

    def test_quotes_expire_spread_across_symbols(self):
        symbols = [f"S{i:02d}" for i in range(30)]
        cache_mod.set_cached(
            {s: Quote(s, s, 10.0, None, None, "USD") for s in symbols}
        )
        ttl = cache_mod.CACHE_TTL
        effs = {
            s: cache_mod.effective_ttl(f"quotes:{s}", ttl) for s in symbols
        }
        age = self._middle_age(effs)
        with cache_mod._connection() as con:
            con.execute("UPDATE quotes SET fetched_at=?", (time.time() - age,))
            con.commit()
        expected = {s for s, e in effs.items() if e > age}
        assert expected and expected != set(symbols)
        assert set(cache_mod.get_cached(symbols, ttl=ttl)) == expected
        hits, _ages = cache_mod.get_cached_with_age(symbols, ttl=ttl)
        assert set(hits) == expected

    def test_fundamentals_and_fx_expire_spread(self):
        symbols = [f"F{i:02d}" for i in range(30)]
        for s in symbols:
            cache_mod.set_fundamental_cached(s, 1.0)
        f_effs = {
            s: cache_mod.effective_ttl(f"fundamentals:{s}", 3600)
            for s in symbols
        }
        f_age = self._middle_age(f_effs)
        with cache_mod._connection() as con:
            con.execute(
                "UPDATE fundamentals SET fetched_at=?", (time.time() - f_age,)
            )
            con.commit()
        got = cache_mod.get_fundamentals_cached(symbols, ttl=3600)
        assert set(got) == {s for s, e in f_effs.items() if e > f_age}

        ccys = [f"{a}{b}C" for a in "ABCD" for b in "EFG"]  # 12 个合法形态币种
        cache_mod.set_fx_cached("USD", {c: 1.5 for c in ccys})
        fx_effs = {
            c: cache_mod.effective_ttl(f"fx:USD:{c}", 300) for c in ccys
        }
        fx_age = self._middle_age(fx_effs)
        with cache_mod._connection() as con:
            con.execute(
                "UPDATE fx_rates SET fetched_at=?", (time.time() - fx_age,)
            )
            con.commit()
        rates, _ages = cache_mod.get_fx_cached("USD", ccys, ttl=300)
        assert set(rates) == {c for c, e in fx_effs.items() if e > fx_age}

    def test_payload_tables_expire_spread(self):
        ttl = 300
        df = pd.DataFrame({"date": ["2026-01-01"], "close": [1.0]})
        keys = [f"k:{i:02d}" for i in range(20)]
        for k in keys:
            cache_mod.set_series_cached(k, df)
            cache_mod.set_json_cached(k, {"v": 1})
        effs = {k: cache_mod.effective_ttl(f"series:{k}", ttl) for k in keys}
        json_effs = {
            k: cache_mod.effective_ttl(f"json:{k}", ttl) for k in keys
        }
        age = self._middle_age(effs)
        with cache_mod._connection() as con:
            con.execute(
                "UPDATE series_cache SET fetched_at=?", (time.time() - age,)
            )
            con.execute(
                "UPDATE json_cache SET fetched_at=?",
                (time.time() - self._middle_age(json_effs),),
            )
            con.commit()
        for k, eff in effs.items():
            got = cache_mod.get_series_cached(k, ttl=ttl)
            assert (got is not None) == (eff > age)
        json_age = self._middle_age(json_effs)
        for k, eff in json_effs.items():
            got = cache_mod.get_json_cached(k, ttl=ttl)
            assert (got is not None) == (eff > json_age)


class TestCacheCoalesce:
    def test_set_cached_keeps_book_value_and_mcap(self, tmp_path, monkeypatch):
        """yfinance 路径 (BVPS/市值恒 None) 不能把库里 akshare 写的值抹成 NULL."""
        db = tmp_path / "var" / "quotes_cache.db"
        monkeypatch.setattr(cache_mod, "CACHE_DB", db)
        cache_mod._ensure_db()
        cache_mod.set_cached(
            {
                "600519.SS": Quote(
                    "600519.SS", "贵州茅台", 1500.0, None, None, "CNY",
                    book_value=38.0, market_cap=1.9e12, source="akshare_em",
                )
            }
        )
        cache_mod.set_cached(
            {"600519.SS": Quote("600519.SS", None, 1510.0, None, None, "CNY")}
        )
        hits, _ = cache_mod.get_cached_with_age(["600519.SS"])
        assert hits["600519.SS"].book_value == pytest.approx(38.0)
        assert hits["600519.SS"].market_cap == pytest.approx(1.9e12)

    def test_set_cached_keeps_name_when_new_source_has_none(self, tmp_path, monkeypatch):
        """yfinance 路径常回 name=None: 不能把长桥/akshare 写的中文名抹掉."""
        db = tmp_path / "var" / "quotes_cache.db"
        monkeypatch.setattr(cache_mod, "CACHE_DB", db)
        cache_mod._ensure_db()
        cache_mod.set_cached(
            {"AAPL": Quote("AAPL", "苹果", 100.0, None, None, "USD", source="longport")}
        )
        cache_mod.set_cached(
            {"AAPL": Quote("AAPL", None, 101.0, None, None, "USD", source="yfinance")}
        )
        hits, _ = cache_mod.get_cached_with_age(["AAPL"])
        assert hits["AAPL"].name == "苹果"
        assert hits["AAPL"].price == pytest.approx(101.0)
        assert hits["AAPL"].source == "yfinance"

    def test_set_cached_keeps_name_when_new_source_has_empty_string(
        self, tmp_path, monkeypatch
    ):
        db = tmp_path / "var" / "quotes_cache.db"
        monkeypatch.setattr(cache_mod, "CACHE_DB", db)
        cache_mod._ensure_db()
        cache_mod.set_cached(
            {"AAPL": Quote("AAPL", "Apple", 100.0, None, None, "USD")}
        )
        cache_mod.set_cached(
            {"AAPL": Quote("AAPL", "", 101.0, None, None, "USD")}
        )
        hits, _ = cache_mod.get_cached_with_age(["AAPL"])
        assert hits["AAPL"].name == "Apple"


class TestBatchReads:
    def test_get_fundamentals_cached_batch(self, tmp_path, monkeypatch):
        """批量读与逐条读语义一致: 命中/过期/负缓存/缺失各归各位."""
        db = tmp_path / "var" / "quotes_cache.db"
        monkeypatch.setattr(cache_mod, "CACHE_DB", db)
        cache_mod._ensure_db()
        cache_mod.set_fundamental_cached("AAPL", 12.5, market_cap=3e12)
        cache_mod.set_fundamental_cached("MSFT", None, market_cap=None)  # 负缓存
        cache_mod.set_fundamental_cached("OLD", 1.0)
        with sqlite3.connect(db) as con:
            con.execute(
                "UPDATE fundamentals SET fetched_at = ? WHERE symbol = 'OLD'",
                (time.time() - 10**6,),
            )
            con.commit()

        out = cache_mod.get_fundamentals_cached(
            ["AAPL", "MSFT", "OLD", "MISSING", "AAPL"], ttl=3600
        )
        assert out["AAPL"] == {"book_value": 12.5, "market_cap": 3e12}
        assert out["MSFT"] == {"book_value": None, "market_cap": None}
        assert "OLD" not in out  # 过期
        assert "MISSING" not in out
        # 逐条 API 仍与批量一致
        assert cache_mod.get_fundamental_cached("AAPL", ttl=3600) == out["AAPL"]

    def test_get_calendar_rows_batch(self, tmp_path, monkeypatch):
        db = tmp_path / "var" / "quotes_cache.db"
        monkeypatch.setattr(cache_mod, "CACHE_DB", db)
        cache_mod._ensure_db()
        cache_mod.set_calendar_row("g:AAPL", [{"type": "earnings", "date": "2026-11-05"}])
        cache_mod.set_calendar_row("g:MSFT", [])  # 负缓存
        out = cache_mod.get_calendar_rows(["g:AAPL", "g:MSFT", "g:MISSING"])
        assert out["g:AAPL"]["events"][0]["date"] == "2026-11-05"
        assert out["g:MSFT"]["events"] == []
        assert "g:MISSING" not in out
        assert cache_mod.get_calendar_row("g:AAPL") == out["g:AAPL"]

    def test_json_cache_ttl_and_prefix_clear(self):
        cache_mod.set_json_cached("valuation_snapshot:AAPL", {"pe": 10})
        cache_mod.set_json_cached("filings:AAPL", {"items": []})
        assert cache_mod.get_json_cached("valuation_snapshot:AAPL", ttl=3600) == {
            "pe": 10
        }

        # 过期的快照按未命中处理
        with cache_mod._connection() as con:
            con.execute(
                "UPDATE json_cache SET fetched_at=? WHERE key=?",
                (time.time() - 7200, "valuation_snapshot:AAPL"),
            )
            con.commit()
        assert cache_mod.get_json_cached("valuation_snapshot:AAPL", ttl=3600) is None

        # 前缀清理只影响对应业务, 不误删财报链接
        assert cache_mod.clear_json_cache("valuation_snapshot:") == 1
        assert cache_mod.get_json_cached("filings:AAPL", ttl=3600) == {"items": []}

        # 全量 clear 也要清掉快照缓存
        cache_mod.set_json_cached("filings:AAPL", {"items": []})
        assert cache_mod.clear() >= 1
        assert cache_mod.get_json_cached("filings:AAPL", ttl=3600) is None

    def test_json_cache_freshness_distinguishes_missing_and_stale(self):
        cache_mod.set_json_cached("k:new", {"v": 1})
        cache_mod.set_json_cached("k:old", {"v": 2})
        with cache_mod._connection() as con:
            con.execute(
                "UPDATE json_cache SET fetched_at=? WHERE key=?",
                (time.time() - 4000, "k:old"),
            )
            con.commit()

        ages = cache_mod.json_cache_freshness(["k:new", "k:old", "k:missing"])
        assert ages["k:new"] < 60
        assert ages["k:old"] > 3600
        assert "k:missing" not in ages


def test_ensure_db_does_not_quarantine_locked_database(tmp_path, monkeypatch):
    """database is locked 属瞬时错误: 不能把正在使用的库 os.replace 隔离."""
    db = tmp_path / "cache.db"
    db.write_bytes(b"")
    monkeypatch.setattr(cache_mod, "CACHE_DB", db)

    def boom(con):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cache_mod, "_create_schema", boom)
    cache_mod._ensure_db()
    assert db.exists()
    assert not list(tmp_path.glob("cache.db.corrupt-*"))


def test_ensure_db_still_recovers_corrupt_file(tmp_path, monkeypatch):
    """真正的坏库仍走隔离重建 (缓存可再生)."""
    db = tmp_path / "cache.db"
    db.write_bytes(b"this is definitely not a sqlite database")
    monkeypatch.setattr(cache_mod, "CACHE_DB", db)
    cache_mod._ensure_db()
    assert db.exists()
    assert list(tmp_path.glob("cache.db.corrupt-*"))
    with sqlite3.connect(db) as con:
        tables = {
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert "quotes" in tables


def test_ensure_db_quarantines_wal_sidecars_with_corrupt_main(tmp_path, monkeypatch):
    """隔离坏库时必须一并搬走 -wal/-shm, 避免旧 WAL 重放进新库."""
    db = tmp_path / "cache.db"
    db.write_bytes(b"this is definitely not a sqlite database")
    wal = tmp_path / "cache.db-wal"
    shm = tmp_path / "cache.db-shm"
    wal.write_bytes(b"stale wal")
    shm.write_bytes(b"stale shm")
    monkeypatch.setattr(cache_mod, "CACHE_DB", db)

    cache_mod._ensure_db()

    assert db.exists()
    backups = list(tmp_path.glob("cache.db.corrupt-*"))
    assert any(p.name.endswith("-wal") for p in backups)
    assert any(p.name.endswith("-shm") for p in backups)
    # 旧边车内容已搬到隔离文件 (SQLite 连接坏库时可能重写 -shm, 只校验存在)
    assert any(p.read_bytes() == b"stale wal" for p in backups)
    with sqlite3.connect(db) as con:
        tables = {
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert "quotes" in tables


def test_runtime_corruption_is_recovered_on_next_access(tmp_path, monkeypatch):
    """进程启动后同 inode 被写坏: 读路径要摘掉 ready 标记, 下次访问隔离重建."""
    db = tmp_path / "cache.db"
    monkeypatch.setattr(cache_mod, "CACHE_DB", db)
    cache_mod._ensure_db()
    cache_mod.set_cached(
        {"AAPL": Quote("AAPL", "Apple", 100.0, 99.0, 1.0, "USD")}
    )
    assert "AAPL" in cache_mod.get_cached(["AAPL"])

    # 就地截断 (inode 不变), 模拟磁盘错误/外部工具覆盖; 同时清掉 WAL 边车,
    # 否则 SQLite 仍会从 WAL 恢复出旧数据 (那也是合法行为)。
    for suffix in ("-wal", "-shm"):
        (tmp_path / f"cache.db{suffix}").unlink(missing_ok=True)
    db.write_bytes(b"this is definitely not a sqlite database")
    assert cache_mod.get_cached(["AAPL"]) == {}
    assert str(db) not in cache_mod._db_ready

    # 下一次访问触发 _ensure_db → 隔离坏库并重建
    assert cache_mod.get_cached(["AAPL"]) == {}
    assert list(tmp_path.glob("cache.db.corrupt-*"))
    cache_mod.set_cached(
        {"MSFT": Quote("MSFT", "Microsoft", 100.0, 99.0, 1.0, "USD")}
    )
    assert "MSFT" in cache_mod.get_cached(["MSFT"])


def test_kline_cache_key_includes_source_flags(monkeypatch):
    from tracker import prices

    calls: list[dict] = []

    def fake_history(symbol, months=12, **kwargs):
        calls.append(kwargs)
        base = 200.0 if kwargs.get("prefer_akshare") else 100.0
        return pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-10-20"]),
                "open": [base],
                "high": [base],
                "low": [base],
                "close": [base],
                "volume": [0.0],
            }
        )

    monkeypatch.setattr(prices, "get_history", fake_history)
    cache_mod.clear()
    default = prices.get_ohlc("0700.HK", months=12)
    akshare = prices.get_ohlc("0700.HK", months=12, prefer_akshare=True)
    assert default["close"].iloc[0] == pytest.approx(100.0)
    assert akshare["close"].iloc[0] == pytest.approx(200.0)
    assert len(calls) == 2


class TestCacheFixes:
    def test_fundamental_cache_coalesces_both_fields(self, tmp_path, monkeypatch):
        """mcap 写入不冲掉已缓存的 BVPS, BVPS 写入也不冲掉 mcap."""
        from tracker import cache as cache_mod

        monkeypatch.setenv(
            "TRACKER_CACHE_DB", str(tmp_path / "q.db")
        )
        importlib = __import__("importlib")
        importlib.reload(cache_mod)
        cache_mod.set_fundamental_cached("AAPL", 12.5)
        cache_mod.set_fundamental_cached("AAPL", None, market_cap=3e12)
        row = cache_mod.get_fundamental_cached("AAPL", ttl=99999)
        assert row["book_value"] == 12.5
        assert row["market_cap"] == 3e12
        cache_mod.set_fundamental_cached("AAPL", 4.0)
        row2 = cache_mod.get_fundamental_cached("AAPL", ttl=99999)
        assert row2["book_value"] == 4.0
        assert row2["market_cap"] == 3e12

    def test_neg_clear_all(self):
        orch.neg_mark("X")
        assert orch.neg_cached("X")
        orch.neg_clear_all()
        assert not orch.neg_cached("X")

    def test_disk_cache_hit_clears_negative(self, monkeypatch):
        """磁盘缓存命中同样是成功: 清出负缓存 (修复前只有源链路径清)."""
        orch.neg_mark("Z")
        monkeypatch.setattr(
            orch.cache_mod,
            "get_cached",
            lambda syms, ttl=300: {
                "Z": Quote(
                    symbol="Z", name="Z", price=1.0, prev_close=1.0,
                    change_pct=0.0, currency="USD",
                )
            },
        )
        quotes, _, _ = orch.get_quotes(["Z"])
        assert "Z" in quotes
        assert not orch.neg_cached("Z")

    def test_base_exception_does_not_destroy_batch(self, monkeypatch):
        """worker 抛 SystemExit 等 BaseException: 单代码记错, 不炸掉整批."""

        class _Provider:
            def fetch_quote(self, p, prefer_first=False):
                if p.yahoo == "BAD":
                    raise SystemExit("worker exit")
                return Quote(
                    symbol=p.yahoo, name=p.yahoo, price=1.0, prev_close=1.0,
                    change_pct=0.0, currency="USD",
                )

        monkeypatch.setattr(orch, "resolve", lambda t: _Provider())
        plist = [parse("BAD"), parse("OK1"), parse("OK2")]
        errors: dict[str, str] = {}
        out = orch._fetch_domain("global", plist, False, errors)
        assert sorted(out) == ["OK1", "OK2"]
        assert "BAD" in errors


def test_truncated_database_recreates_schema_at_same_inode(tmp_path, monkeypatch):
    """库被就地截断成 0 字节 (inode 不变) 后仍要自动重建表, 不能永久 miss."""
    db = tmp_path / "cache.db"
    monkeypatch.setattr(cache_mod, "CACHE_DB", db)
    cache_mod._db_ready.clear()
    cache_mod._ensure_db()
    cache_mod.set_cached(
        {"AAPL": Quote("AAPL", "Apple", 100.0, 99.0, 1.0, "USD")}
    )
    for suffix in ("-wal", "-shm"):
        (tmp_path / f"cache.db{suffix}").unlink(missing_ok=True)
    db.write_bytes(b"")

    assert cache_mod.get_cached(["AAPL"]) == {}
    # 读写都要能触发重建, 而不是一直返回空/静默不写
    cache_mod.set_cached(
        {"MSFT": Quote("MSFT", "Microsoft", 100.0, 99.0, 1.0, "USD")}
    )
    assert "MSFT" in cache_mod.get_cached(["MSFT"])
    assert cache_mod.clear_quotes() >= 0


def test_clear_cache_corruption_is_readable_error(tmp_path, monkeypatch):
    """运行期损坏时 cache clear 抛 RuntimeError, 且摘掉 ready 以便下次自愈."""
    db = tmp_path / "cache.db"
    monkeypatch.setattr(cache_mod, "CACHE_DB", db)
    cache_mod._db_ready.clear()
    cache_mod._ensure_db()
    cache_mod.set_cached(
        {"AAPL": Quote("AAPL", "Apple", 100.0, 99.0, 1.0, "USD")}
    )
    for suffix in ("-wal", "-shm"):
        (tmp_path / f"cache.db{suffix}").unlink(missing_ok=True)
    db.write_bytes(b"this is definitely not a sqlite database")

    with pytest.raises(RuntimeError, match="缓存数据库"):
        cache_mod.clear_quotes()
    assert str(db) not in cache_mod._db_ready
    # 下一次访问隔离坏库并重建, 恢复可写
    cache_mod.set_cached(
        {"MSFT": Quote("MSFT", "Microsoft", 100.0, 99.0, 1.0, "USD")}
    )
    assert "MSFT" in cache_mod.get_cached(["MSFT"])


def test_fundamental_cache_filters_non_finite():
    """±Infinity 不能当作有效基本面落库 (否则 6h 内在 snapshot JSON 里变非法)."""
    from tracker import cache as cache_mod

    cache_mod.set_fundamental_cached(
        "INF.US", float("inf"), market_cap=float("-inf")
    )
    hit = cache_mod.get_fundamental_cached("INF.US", ttl=3600)
    assert hit == {"book_value": None, "market_cap": None}
    # 正常值仍然有效
    cache_mod.set_fundamental_cached("OK.US", 12.5, market_cap=3e9)
    assert cache_mod.get_fundamental_cached("OK.US", ttl=3600) == {
        "book_value": 12.5,
        "market_cap": 3e9,
    }


def test_cache_domains_can_be_imported_directly():
    """回归: cache_domains 与 cache 的再导出不能形成循环导入.

    直接 ``import tracker.cache_domains`` 时, cache.py 末尾的
    ``from .cache_domains import ...`` 曾让双方在导入阶段互等。
    """
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            "-c",
            "import tracker.cache_domains as d; assert callable(d.clear_fx)",
        ],
        check=True,
    )


def test_quote_cache_normalizes_cnh_and_stablecoin_currencies():
    """旧缓存里的 CNH/USDT 币种归一为 CNY/USD, 避免币种口径漂移."""
    set_cached(
        {
            "82318.HK": Quote("82318.HK", None, 40.0, None, None, "CNH"),
            "BTC-USDT": Quote("BTC-USDT", None, 61000.0, None, None, "USDT"),
        }
    )
    hits, _ = cache_mod.get_cached_with_age(["82318.HK", "BTC-USDT"])
    assert hits["82318.HK"].currency == "CNY"
    assert hits["BTC-USDT"].currency == "USD"


def test_fx_cache_canonicalizes_stablecoin_and_cnh():
    """汇率缓存按规范化币种读写, 兼容 base=USDT/CNH 与 USDT/CNH 目标币种."""
    cache_mod.set_fx_cached("USDT", {"CNY": 0.14, "USDT": 1.0})
    assert cache_mod.get_fx_cached("USD", ["CNY"])[0] == {"CNY": 0.14}
    assert cache_mod.get_fx_cached("USDT", ["CNY"])[0] == {"CNY": 0.14}
    assert cache_mod.get_fx_cached("USDT", ["USD"])[0] == {"USD": 1.0}

    cache_mod.set_fx_cached("CNY", {"USDT": 7.1, "CNH": 1.0})
    assert cache_mod.get_fx_cached("CNY", ["USD"])[0] == {"USD": 7.1}
    assert cache_mod.get_fx_cached("CNY", ["CNH"])[0] == {"CNH": 1.0}


def test_effective_currency_uses_cached_quote_for_multi_counter_symbols():
    """K线标签/比例线币种优先采用行情缓存自报币种 (如港股美元柜台)."""
    from tracker import prices

    assert prices.effective_currency("9070.HK") == "HKD"
    cache_mod.set_cached(
        {"9070.HK": Quote("9070.HK", None, 10.0, None, None, "USD")}
    )
    assert prices.effective_currency("9070.HK") == "USD"
    assert prices.effective_currency("HEAL.L") == "GBP"


def test_build_ratio_uses_effective_currency_for_fx(monkeypatch):
    """比值汇率调整按实际报价币种判断: 9070.HK 缓存为 USD 时不误取 HKD→USD."""
    from tracker import charting, fx as fx_mod
    from tracker.cli import compare

    cache_mod.set_cached(
        {"9070.HK": Quote("9070.HK", None, 10.0, None, None, "USD")}
    )
    df = pd.DataFrame(
        {"date": pd.to_datetime(["2025-01-06"]), "close": [10.0]}
    )

    def boom(*a, **k):
        raise AssertionError("同为 USD 不应请求汇率历史")

    monkeypatch.setattr(compare, "resolve_inputs", lambda args: (["AAPL", "9070.HK"], []))
    monkeypatch.setattr(fx_mod, "get_fx_history", boom)
    captured = {}

    def fake_build(frames, num, den, *, period="daily", fx_df=None, fx_pair=None, fx_missing=False):
        captured["fx_df"] = fx_df
        return {"ok": True}

    monkeypatch.setattr(charting, "build_ratio_series", fake_build)
    out = compare._build_ratio(
        {"AAPL": df, "9070.HK": df},
        ["AAPL", "9070.HK"],
        "daily",
        fx_adjust=True,
    )
    assert out == {"ok": True}
    assert captured["fx_df"] is None
