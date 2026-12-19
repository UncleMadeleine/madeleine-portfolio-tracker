"""CLI 测试: 离线部分 (watchlist 增删改查 / 缓存管理 / JSON 快照)."""

import json

import pandas as pd
import pytest
from tracker import cli
from tracker.cache import set_cached
from tracker.prices import Quote
from tracker.services.snapshot import snapshot_json


def _run(capsys, *argv):
    cli.main(list(argv))
    return capsys.readouterr().out


def _load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


class TestWatchlistCli:
    def test_add_new_entry(self, tmp_path, capsys):
        f = tmp_path / "w.json"
        f.write_text(json.dumps({"watchlist": []}), encoding="utf-8")
        out = _run(
            capsys,
            "watchlist",
            "add",
            "AAPL",
            "--file",
            str(f),
            "--list",
            "科技",
            "--upper1",
            "250",
            "--note",
            "苹果",
        )
        assert "新增 AAPL" in out
        data = _load(f)
        assert data["watchlist"] == [
            {
                "symbol": "AAPL",
                "lists": ["科技"],
                "upper_1": 250.0,
                "note": "苹果",
                "type": "global",
            }
        ]

    def test_add_normalizes_market_list_alias(self, tmp_path, capsys):
        """--list hk 等市场别名落盘为规范列表名, 不创建独立 hk 列表."""
        f = tmp_path / "w.json"
        f.write_text(json.dumps({"watchlist": []}), encoding="utf-8")
        _run(
            capsys,
            "watchlist",
            "add",
            "1075.HK",
            "--file",
            str(f),
            "--list",
            "hk",
        )
        assert _load(f)["watchlist"][0]["lists"] == ["港股"]

    def test_add_writes_name(self, tmp_path, capsys):
        """--name 落盘到条目 name 字段 (此前 add 从不写 name)."""
        f = tmp_path / "w.json"
        f.write_text(json.dumps({"watchlist": []}), encoding="utf-8")
        _run(
            capsys,
            "watchlist",
            "add",
            "AAPL",
            "--file",
            str(f),
            "--name",
            "苹果",
            "--note",
            "关注",
        )
        e = _load(f)["watchlist"][0]
        assert e["name"] == "苹果"
        assert e["note"] == "关注"

    def test_add_updates_name_on_existing(self, tmp_path, capsys):
        """已存在条目: --name 覆盖旧名, 未指定时保留原值."""
        f = tmp_path / "w.json"
        f.write_text(
            json.dumps(
                {"watchlist": [{"symbol": "TSLA", "lists": ["科技"], "name": "特斯拉"}]}
            ),
            encoding="utf-8",
        )
        _run(
            capsys, "watchlist", "add", "TSLA", "--file", str(f), "--upper1", "500"
        )
        assert _load(f)["watchlist"][0]["name"] == "特斯拉"
        _run(capsys, "watchlist", "add", "TSLA", "--file", str(f), "--name", "Tesla")
        assert _load(f)["watchlist"][0]["name"] == "Tesla"

    def test_add_merges_existing(self, tmp_path, capsys):
        f = tmp_path / "w.json"
        f.write_text(
            json.dumps(
                {"watchlist": [{"symbol": "TSLA", "lists": ["科技"], "upper_1": 420}]}
            ),
            encoding="utf-8",
        )
        out = _run(
            capsys,
            "watchlist",
            "add",
            "TSLA",
            "--file",
            str(f),
            "--list",
            "美股",
            "--upper1",
            "500",
        )
        assert "更新 TSLA" in out
        data = _load(f)
        e = data["watchlist"][0]
        assert e["lists"] == ["科技", "美股"]
        assert e["upper_1"] == 500.0

    def test_add_clear_threshold_flags(self, tmp_path, capsys):
        """--clear-* 显式清空阈值 (此前只能写 0, 0 会被当成有效阈值)."""
        f = tmp_path / "w.json"
        f.write_text(
            json.dumps(
                {
                    "watchlist": [
                        {
                            "symbol": "AAPL",
                            "lists": ["默认"],
                            "upper_1": 250,
                            "upper_2": 300,
                            "lower_1": 100,
                            "lower_2": 90,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        out = _run(
            capsys,
            "watchlist",
            "add",
            "AAPL",
            "--file",
            str(f),
            "--clear-upper2",
            "--clear-lower2",
        )
        e = _load(f)["watchlist"][0]
        assert e["upper_1"] == 250.0  # 未指定的阈值保留
        assert e["lower_1"] == 100.0
        assert "upper_2" not in e
        assert "lower_2" not in e
        assert "清除" in out

    def test_add_clear_flag_on_new_entry_is_noop(self, tmp_path, capsys):
        """新条目的 --clear-* 无值可清: 照常新增, 不落 0/空阈值."""
        f = tmp_path / "w.json"
        f.write_text(json.dumps({"watchlist": []}), encoding="utf-8")
        _run(
            capsys,
            "watchlist",
            "add",
            "AAPL",
            "--file",
            str(f),
            "--clear-lower2",
        )
        e = _load(f)["watchlist"][0]
        assert e["symbol"] == "AAPL"
        assert not {"upper_1", "upper_2", "lower_1", "lower_2"} & set(e)

    def test_add_rejects_zero_and_negative_threshold(self, tmp_path, capsys):
        """0/负阈值没有意义: 写盘前报错, 不再留下 lower_2=0 污染日报."""
        f = tmp_path / "w.json"
        before = {"watchlist": [{"symbol": "AAPL", "lists": ["默认"], "lower_2": 90}]}
        f.write_text(json.dumps(before), encoding="utf-8")
        for bad in ("0", "-1"):
            with pytest.raises(SystemExit) as exc:
                cli.main(
                    ["watchlist", "add", "AAPL", "--file", str(f), "--lower2", bad]
                )
            assert exc.value.code == 2
            assert "必须为正数" in capsys.readouterr().err
        assert _load(f)["watchlist"][0]["lower_2"] == 90  # 文件未被改动

    def test_add_rejects_value_and_clear_conflict(self, tmp_path, capsys):
        """同时设值与清除同一阈值 → 报错退出 (不猜优先级)."""
        f = tmp_path / "w.json"
        f.write_text(
            json.dumps({"watchlist": [{"symbol": "AAPL", "lists": ["默认"]}]}),
            encoding="utf-8",
        )
        with pytest.raises(SystemExit) as exc:
            cli.main(
                [
                    "watchlist",
                    "add",
                    "AAPL",
                    "--file",
                    str(f),
                    "--upper1",
                    "250",
                    "--clear-upper1",
                ]
            )
        assert exc.value.code == 2
        assert "不能同时使用" in capsys.readouterr().err
        assert "upper_1" not in _load(f)["watchlist"][0]

    def test_add_invalid_symbol_skipped(self, tmp_path, capsys):
        f = tmp_path / "w.json"
        f.write_text(json.dumps({"watchlist": []}), encoding="utf-8")
        # 全部代码都无法识别: 不写盘 (不在新路径上凭空建空文件), 非 0 退出
        with pytest.raises(SystemExit) as exc:
            _run(capsys, "watchlist", "add", "BAD.ZZ", "--file", str(f))
        assert exc.value.code != 0
        cap = capsys.readouterr()
        assert "跳过 BAD.ZZ" in cap.out
        assert "没有可添加的有效代码" in cap.err
        assert _load(f)["watchlist"] == []

    def test_add_invalid_symbol_does_not_create_new_file(self, tmp_path, capsys):
        """全部无效时连 --file 指向的新文件都不能创建 (edit 上下文会无条件保存)."""
        f = tmp_path / "new-w.json"
        with pytest.raises(SystemExit):
            _run(capsys, "watchlist", "add", "BAD.ZZ", "--file", str(f))
        assert not f.exists()

    def test_add_partial_failure_writes_valid_and_reports(self, tmp_path, capsys):
        f = tmp_path / "w.json"
        f.write_text(json.dumps({"watchlist": []}), encoding="utf-8")
        out = _run(
            capsys, "watchlist", "add", "AAPL", "BAD.ZZ", "--file", str(f)
        )
        # 有效代码照常写入, 无效代码以 ⚠ 明示 (不混在 ✅ 里)
        assert "新增 AAPL" in out
        assert "⚠ 跳过 BAD.ZZ" in out
        assert _load(f)["watchlist"][0]["symbol"] == "AAPL"

    def test_remove_normalized_hk(self, tmp_path, capsys):
        f = tmp_path / "w.json"
        f.write_text(
            json.dumps({"watchlist": [{"symbol": "0700.HK", "lists": ["默认"]}]}),
            encoding="utf-8",
        )
        out = _run(capsys, "watchlist", "remove", "00700.HK", "--file", str(f))
        assert "0700.HK" in out
        assert _load(f)["watchlist"] == []

    def test_remove_missing(self, tmp_path, capsys):
        f = tmp_path / "w.json"
        f.write_text(json.dumps({"watchlist": [{"symbol": "AAPL"}]}), encoding="utf-8")
        out = _run(capsys, "watchlist", "remove", "NVDA", "--file", str(f))
        assert "未找到" in out
        assert len(_load(f)["watchlist"]) == 1

    def test_remove_from_one_list_keeps_entry(self, tmp_path, capsys):
        f = tmp_path / "w.json"
        f.write_text(
            json.dumps({"watchlist": [{"symbol": "AAPL", "lists": ["科技", "美股"]}]}),
            encoding="utf-8",
        )
        out = _run(
            capsys, "watchlist", "remove", "AAPL", "--file", str(f), "--list", "科技"
        )
        assert "已删除" in out
        assert _load(f)["watchlist"] == [
            {"symbol": "AAPL", "lists": ["美股"], "type": "global"}
        ]

    def test_remove_from_last_list_deletes_entry(self, tmp_path, capsys):
        f = tmp_path / "w.json"
        f.write_text(
            json.dumps({"watchlist": [{"symbol": "AAPL", "lists": ["科技"]}]}),
            encoding="utf-8",
        )
        _run(capsys, "watchlist", "remove", "AAPL", "--file", str(f), "--list", "科技")
        assert _load(f)["watchlist"] == []

    def test_remove_not_in_scope_list_keeps_entry(self, tmp_path, capsys):
        f = tmp_path / "w.json"
        f.write_text(
            json.dumps({"watchlist": [{"symbol": "AAPL", "lists": ["默认"]}]}),
            encoding="utf-8",
        )
        out = _run(
            capsys, "watchlist", "remove", "AAPL", "--file", str(f), "--list", "科技"
        )
        assert "未找到" in out
        assert _load(f)["watchlist"] == [
            {"symbol": "AAPL", "lists": ["默认"], "type": "global"}
        ]

    def test_list_no_quotes(self, tmp_path, capsys):
        f = tmp_path / "w.json"
        f.write_text(
            json.dumps(
                {"watchlist": [{"symbol": "AAPL", "lists": ["科技"], "upper_1": 250}]}
            ),
            encoding="utf-8",
        )
        out = _run(capsys, "watchlist", "list", "--file", str(f), "--no-quotes")
        assert "AAPL" in out
        assert "科技" in out
        assert "upper_1=250" in out

    def test_remove_comma_separated_scope(self, tmp_path, capsys):
        """--list 支持逗号分隔多个列表, 与 add 的语义一致."""
        f = tmp_path / "w.json"
        f.write_text(
            json.dumps(
                {"watchlist": [{"symbol": "AAPL", "lists": ["科技", "美股", "核心"]}]}
            ),
            encoding="utf-8",
        )
        out = _run(
            capsys,
            "watchlist",
            "remove",
            "AAPL",
            "--file",
            str(f),
            "--list",
            "科技,美股",
        )
        assert "已删除" in out
        # 仅移除指定两个列表, 仍保留「核心」
        assert _load(f)["watchlist"] == [
            {"symbol": "AAPL", "lists": ["核心"], "type": "global"}
        ]

    def test_add_json_output(self, tmp_path, capsys):
        f = tmp_path / "w.json"
        f.write_text(json.dumps({"watchlist": []}), encoding="utf-8")
        out = _run(
            capsys,
            "watchlist",
            "add",
            "AAPL",
            "--file",
            str(f),
            "--list",
            "科技",
            "--json",
        )
        data = json.loads(out)
        assert data["changed"] == ["新增 AAPL"]
        assert data["watchlist"][0]["symbol"] == "AAPL"


class TestWatchlistTriggeredCli:
    """watchlist triggered: 只输出到达阈值的自选, 不打印未触发条目."""

    def _watchlist(self, tmp_path):
        f = tmp_path / "w.json"
        f.write_text(
            json.dumps(
                {
                    "watchlist": [
                        {"symbol": "TSLA", "lists": ["科技"], "upper_1": 420},
                        {"symbol": "NVDA", "lists": ["科技"], "upper_1": 260},
                    ]
                }
            ),
            encoding="utf-8",
        )
        return f

    def _fake_quotes(
        self,
        symbols,
        prefer_akshare=False,
        use_ibkr=False,
        use_longport=False,
        crypto_source="auto",
        source_strict=False,
    ):
        data = {
            "TSLA": Quote("TSLA", "Tesla", 500.0, 480.0, 4.17, "USD"),
            "NVDA": Quote("NVDA", "NVIDIA", 120.0, 118.0, 1.69, "USD"),
        }
        return {s: data[s] for s in symbols if s in data}, {}, []

    def test_only_triggered_output(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(cli.prices, "get_quotes", self._fake_quotes)
        out = _run(
            capsys, "watchlist", "triggered", "--file", str(self._watchlist(tmp_path))
        )
        assert "🔔 阈值提醒 (1)" in out
        assert "TSLA" in out
        assert "NVDA" not in out

    def test_triggered_json(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(cli.prices, "get_quotes", self._fake_quotes)
        out = _run(
            capsys,
            "watchlist",
            "triggered",
            "--file",
            str(self._watchlist(tmp_path)),
            "--json",
        )
        data = json.loads(out)
        assert data["count"] == 1
        assert [x["symbol"] for x in data["triggered"]] == ["TSLA"]
        assert data["triggered"][0]["status"] == "🟠 突破上限 I"

    def test_no_trigger_message(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(cli.prices, "get_quotes", self._fake_quotes)
        f = tmp_path / "w.json"
        f.write_text(
            json.dumps({"watchlist": [{"symbol": "NVDA", "upper_1": 260}]}),
            encoding="utf-8",
        )
        out = _run(capsys, "watchlist", "triggered", "--file", str(f))
        assert "暂无阈值触发" in out
        assert "NVDA" not in out


class TestPortfolioCli:
    def test_add_new_holding(self, tmp_path, capsys):
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps({"base_currency": "CNY", "holdings": []}), encoding="utf-8"
        )
        out = _run(
            capsys,
            "portfolio",
            "add",
            "AAPL",
            "--portfolio",
            str(f),
            "--quantity",
            "10",
            "--avg-cost",
            "180",
        )
        assert "新增 AAPL" in out
        data = _load(f)
        assert data["holdings"] == [
            {"symbol": "AAPL", "quantity": 10.0, "avg_cost": 180.0, "type": "global"}
        ]

    def test_add_updates_existing(self, tmp_path, capsys):
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps(
                {
                    "base_currency": "CNY",
                    "holdings": [{"symbol": "AAPL", "quantity": 5, "avg_cost": 150}],
                }
            ),
            encoding="utf-8",
        )
        out = _run(
            capsys,
            "portfolio",
            "add",
            "AAPL",
            "--portfolio",
            str(f),
            "--quantity",
            "10",
            "--avg-cost",
            "180",
        )
        assert "更新 AAPL" in out
        h = _load(f)["holdings"][0]
        assert h["quantity"] == 10.0
        assert h["avg_cost"] == 180.0

    def test_add_without_quantity_errors(self, tmp_path, capsys):
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps({"base_currency": "CNY", "holdings": []}), encoding="utf-8"
        )
        with pytest.raises(SystemExit):
            _run(capsys, "portfolio", "add", "AAPL", "--portfolio", str(f))

    def test_add_invalid_symbol_does_not_create_new_file(self, tmp_path, capsys):
        """全部无效时不在 --portfolio 新路径凭空创建空持仓文件."""
        f = tmp_path / "new-p.json"
        with pytest.raises(SystemExit):
            _run(
                capsys,
                "portfolio",
                "add",
                "BAD.ZZ",
                "--portfolio",
                str(f),
                "--quantity",
                "1",
            )
        assert not f.exists()

    def test_add_manual_quantity_invalidates_wallet_ledger(self, tmp_path, capsys):
        """手工改总数量后作废旧来源台账, 避免下次钱包导入把旧分量加回来."""
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps(
                {
                    "base_currency": "CNY",
                    "holdings": [
                        {
                            "symbol": "BTC-USD",
                            "quantity": 10,
                            "source_quantities": {"wallet:eth:0xabc": 10},
                            "import_source": "wallet:eth:0xabc",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        _run(
            capsys,
            "portfolio",
            "add",
            "BTC-USD",
            "--portfolio",
            str(f),
            "--quantity",
            "3.5",
        )
        h = _load(f)["holdings"][0]
        assert h["quantity"] == 3.5
        assert "source_quantities" not in h
        # import_source 保留: 同一钱包来源下次导入按覆盖该来源处理 (幂等),
        # 不会与手改数量相加造成数量虚增。
        assert h["import_source"] == "wallet:eth:0xabc"

    def test_add_normalizes_hk(self, tmp_path, capsys):
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps({"base_currency": "CNY", "holdings": []}), encoding="utf-8"
        )
        _run(
            capsys,
            "portfolio",
            "add",
            "00700.HK",
            "--portfolio",
            str(f),
            "--quantity",
            "100",
            "--avg-cost",
            "330",
        )
        assert _load(f)["holdings"][0]["symbol"] == "0700.HK"

    def test_remove(self, tmp_path, capsys):
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps(
                {
                    "base_currency": "CNY",
                    "holdings": [
                        {"symbol": "AAPL", "quantity": 10, "avg_cost": 180},
                        {"symbol": "NVDA", "quantity": 5, "avg_cost": 90},
                    ],
                }
            ),
            encoding="utf-8",
        )
        out = _run(capsys, "portfolio", "remove", "AAPL", "--portfolio", str(f))
        assert "AAPL" in out
        data = _load(f)
        assert len(data["holdings"]) == 1
        assert data["holdings"][0]["symbol"] == "NVDA"

    def test_remove_missing(self, tmp_path, capsys):
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps(
                {
                    "base_currency": "CNY",
                    "holdings": [{"symbol": "AAPL", "quantity": 10}],
                }
            ),
            encoding="utf-8",
        )
        out = _run(capsys, "portfolio", "remove", "NVDA", "--portfolio", str(f))
        assert "未找到" in out
        assert len(_load(f)["holdings"]) == 1

    def test_list_json(self, tmp_path, capsys):
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps(
                {
                    "base_currency": "USD",
                    "holdings": [{"symbol": "AAPL", "quantity": 10, "avg_cost": 180}],
                }
            ),
            encoding="utf-8",
        )
        out = _run(capsys, "portfolio", "list", "--portfolio", str(f), "--json")
        data = json.loads(out)
        assert data["base_currency"] == "USD"
        assert data["holdings"][0]["symbol"] == "AAPL"

    def test_set_base(self, tmp_path, capsys):
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps(
                {
                    "base_currency": "CNY",
                    "holdings": [{"symbol": "AAPL", "quantity": 10}],
                }
            ),
            encoding="utf-8",
        )
        out = _run(capsys, "portfolio", "set-base", "USD", "--portfolio", str(f))
        assert "CNY" in out and "USD" in out
        assert _load(f)["base_currency"] == "USD"

    def test_corrupt_file_reports_readable_error(self, tmp_path, capsys):
        """portfolio.json 损坏时报可读错误并以退出码 2 结束, 不抛 traceback."""
        f = tmp_path / "p.json"
        f.write_text("{ broken", encoding="utf-8")
        with pytest.raises(SystemExit) as exc:
            _run(capsys, "portfolio", "list", "--portfolio", str(f))
        assert exc.value.code == 2
        assert "不是合法 JSON" in capsys.readouterr().err


class TestHistoryCli:
    def test_history_json_nulls_missing_ohlcv(self, capsys, monkeypatch):
        """缺 open/high/low/volume 的行必须输出 null, 不能是裸 NaN (非法 JSON)."""
        df = pd.DataFrame(
            [
                {
                    "date": pd.Timestamp("2024-01-02"),
                    "open": float("nan"),
                    "high": float("nan"),
                    "low": float("nan"),
                    "close": 1.5,
                    "volume": float("nan"),
                },
                {
                    "date": pd.Timestamp("2024-01-03"),
                    "open": 1.6,
                    "high": 1.7,
                    "low": 1.5,
                    "close": 1.65,
                    "volume": 100.0,
                },
            ]
        )
        monkeypatch.setattr("tracker.prices.get_history", lambda *a, **k: df)
        out = _run(capsys, "history", "AAPL", "--json")
        assert "NaN" not in out
        rows = json.loads(out)
        assert rows[0]["open"] is None
        assert rows[1]["close"] == 1.65


class TestImportWalletCli:
    """import-wallet 子命令 (RPC 全部 mock, 离线)."""

    ADDR = "0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045"

    def _mock_rpc(self, monkeypatch, native_wei: int):
        import tracker.wallet as wallet_mod

        class _Resp:
            status_code = 200

            def __init__(self, body):
                self._body = body

            def json(self):
                return self._body

        class _Req:
            def post(self, url, json=None, params=None, timeout=None, headers=None):
                if json["method"] == "eth_getBalance":
                    return _Resp({"result": hex(native_wei)})
                return _Resp({"result": "0x0"})  # 所有 ERC-20 余额为 0

        monkeypatch.setattr(wallet_mod, "_requests", lambda: _Req())

    def test_import_wallet_json(self, capsys, monkeypatch):
        self._mock_rpc(monkeypatch, 2 * 10**18)
        out = _run(capsys, "import-wallet", "eth", self.ADDR, "--json")
        payload = json.loads(out)
        assert payload["chain"] == "eth"
        assert payload["address"] == self.ADDR.lower()
        assert payload["holdings"] == [
            {
                "symbol": "ETH-USD",
                "quantity": 2.0,
                "contract": None,
                "source": "native",
                "chain": "eth",
            }
        ]

    def test_import_wallet_add_writes_portfolio(self, tmp_path, capsys, monkeypatch):
        self._mock_rpc(monkeypatch, 2 * 10**18)
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps(
                {
                    "base_currency": "CNY",
                    "holdings": [{"symbol": "AAPL", "quantity": 10}],
                }
            ),
            encoding="utf-8",
        )
        out = _run(
            capsys,
            "import-wallet",
            "eth",
            self.ADDR,
            "--portfolio",
            str(f),
            "--add",
        )
        assert "已写入 1 个代币" in out
        assert "ETH-USD" in out
        data = _load(f)
        assert [h["symbol"] for h in data["holdings"]] == ["AAPL", "ETH-USD"]
        assert data["holdings"][1]["type"] == "crypto"
        assert data["base_currency"] == "CNY"

    def test_import_wallet_overwrite_clears_emptied_wallet(
        self, tmp_path, capsys, monkeypatch
    ):
        """钱包余额归零后 --overwrite 必须清掉旧持仓 (不能因 rows 为空而跳过)."""
        self._mock_rpc(monkeypatch, 0)
        f = tmp_path / "p.json"
        src = f"wallet:eth:{self.ADDR.lower()}"
        f.write_text(
            json.dumps(
                {
                    "base_currency": "CNY",
                    "holdings": [
                        {
                            "symbol": "ETH-USD",
                            "quantity": 1.0,
                            "type": "crypto",
                            "import_source": src,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        _run(
            capsys,
            "import-wallet",
            "eth",
            self.ADDR,
            "--portfolio",
            str(f),
            "--overwrite",
        )
        assert _load(f)["holdings"] == []

    def test_import_wallet_unsupported_chain(self, capsys):
        with pytest.raises(SystemExit) as exc:
            _run(capsys, "import-wallet", "cosmos", self.ADDR)
        assert exc.value.code == 2
        assert "不支持的链" in capsys.readouterr().err

    def test_import_wallet_json_add_emits_single_object(
        self, tmp_path, capsys, monkeypatch
    ):
        """--json 与 --add 同用时只能输出一个 JSON 对象 (两个拼接会解析失败)."""
        self._mock_rpc(monkeypatch, 2 * 10**18)
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps({"base_currency": "CNY", "holdings": []}), encoding="utf-8"
        )
        out = _run(
            capsys,
            "import-wallet",
            "eth",
            self.ADDR,
            "--portfolio",
            str(f),
            "--add",
            "--json",
        )
        payload = json.loads(out)
        assert payload["chain"] == "eth"
        assert payload["import"]["written"] is True
        assert payload["import"]["added"] == ["ETH-USD"]


class TestImportCli:
    """统一 import 子命令 (file 离线; wallet 的 RPC 全部 mock)."""

    ADDR = "0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045"
    CSV = "证券代码,证券名称,持仓数量,成本价\n600519,贵州茅台,10,1500\n"

    def _csv(self, tmp_path):
        f = tmp_path / "pos.csv"
        f.write_text(self.CSV, encoding="utf-8")
        return f

    def _portfolio(self, tmp_path):
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps(
                {
                    "base_currency": "CNY",
                    "holdings": [{"symbol": "AAPL", "quantity": 10}],
                }
            ),
            encoding="utf-8",
        )
        return f

    def _mock_rpc(self, monkeypatch, native_wei: int):
        import tracker.wallet as wallet_mod

        class _Resp:
            status_code = 200

            def __init__(self, body):
                self._body = body

            def json(self):
                return self._body

        class _Req:
            def post(self, url, json=None, params=None, timeout=None, headers=None):
                if json["method"] == "eth_getBalance":
                    return _Resp({"result": hex(native_wei)})
                return _Resp({"result": "0x0"})

        monkeypatch.setattr(wallet_mod, "_requests", lambda: _Req())

    def test_import_file_append(self, tmp_path, capsys):
        pf = self._portfolio(tmp_path)
        out = _run(
            capsys, "import", "file", str(self._csv(tmp_path)), "--portfolio", str(pf)
        )
        assert "已写入" in out and "新增 1" in out
        data = _load(pf)
        assert [h["symbol"] for h in data["holdings"]] == ["AAPL", "600519.SS"]

    def test_import_file_overwrite(self, tmp_path, capsys):
        pf = self._portfolio(tmp_path)
        out = _run(
            capsys,
            "import",
            "file",
            str(self._csv(tmp_path)),
            "--portfolio",
            str(pf),
            "--overwrite",
        )
        assert "覆盖" in out
        data = _load(pf)
        assert [h["symbol"] for h in data["holdings"]] == ["600519.SS"]

    def test_import_file_dry_run_json(self, tmp_path, capsys):
        pf = self._portfolio(tmp_path)
        out = _run(
            capsys,
            "import",
            "file",
            str(self._csv(tmp_path)),
            "--portfolio",
            str(pf),
            "--dry-run",
            "--json",
        )
        payload = json.loads(out)
        assert payload["source"] == "file"
        assert payload["mode"] == "append"
        assert payload["written"] is False
        assert payload["positions"][0]["symbol"] == "600519.SS"
        assert len(_load(pf)["holdings"]) == 1

    def test_import_file_missing(self, tmp_path, capsys):
        with pytest.raises(SystemExit):
            _run(
                capsys,
                "import",
                "file",
                str(tmp_path / "nope.csv"),
                "--portfolio",
                str(self._portfolio(tmp_path)),
            )

    def test_import_wallet_append(self, tmp_path, capsys, monkeypatch):
        self._mock_rpc(monkeypatch, 2 * 10**18)
        pf = self._portfolio(tmp_path)
        out = _run(capsys, "import", "wallet", "eth", self.ADDR, "--portfolio", str(pf))
        assert "已写入" in out
        data = _load(pf)
        assert [h["symbol"] for h in data["holdings"]] == ["AAPL", "ETH-USD"]

    def test_import_wallet_prunes_zero_balance(self, tmp_path, capsys, monkeypatch):
        """统一 import wallet 也要像 import-wallet --add 一样清理已归零持仓."""
        self._mock_rpc(monkeypatch, 2 * 10**18)
        pf = self._portfolio(tmp_path)
        _run(capsys, "import", "wallet", "eth", self.ADDR, "--portfolio", str(pf))
        assert "ETH-USD" in [h["symbol"] for h in _load(pf)["holdings"]]

        self._mock_rpc(monkeypatch, 0)
        _run(capsys, "import", "wallet", "eth", self.ADDR, "--portfolio", str(pf))
        assert [h["symbol"] for h in _load(pf)["holdings"]] == ["AAPL"]

    def test_import_wallet_dry_run(self, tmp_path, capsys, monkeypatch):
        self._mock_rpc(monkeypatch, 2 * 10**18)
        pf = self._portfolio(tmp_path)
        out = _run(
            capsys,
            "import",
            "wallet",
            "eth",
            self.ADDR,
            "--portfolio",
            str(pf),
            "--dry-run",
            "--json",
        )
        payload = json.loads(out)
        assert payload["source"] == "wallet"
        assert payload["written"] is False
        assert payload["positions"][0]["symbol"] == "ETH-USD"
        assert len(_load(pf)["holdings"]) == 1


class TestCacheCli:
    def test_cache_info_and_clear(self, tmp_path, capsys, monkeypatch):
        db = tmp_path / "test_quotes_cache.db"
        monkeypatch.setattr("tracker.cache.CACHE_DB", db)
        set_cached(
            {
                "AAPL": Quote(
                    symbol="AAPL",
                    name="Apple",
                    price=150.0,
                    prev_close=148.0,
                    change_pct=1.35,
                    currency="USD",
                )
            }
        )
        out = _run(capsys, "cache", "info")
        assert "总条数: 1" in out
        assert "日历缓存: 0 组" in out
        assert "AAPL" not in out

        out = _run(capsys, "cache", "clear")
        assert "已清空" in out
        out = _run(capsys, "cache", "info", "--json")
        info = json.loads(out)
        assert info["total"] == 0


class TestReportCli:
    def _watchlist(self, tmp_path):
        f = tmp_path / "w.json"
        f.write_text(
            json.dumps(
                {
                    "watchlist": [
                        {
                            "symbol": "TSLA",
                            "lists": ["科技", "美股"],
                            "upper_1": 420,
                            "upper_2": 450,
                            "note": "两级提醒",
                        },
                        {"symbol": "NVDA", "lists": ["科技"], "upper_1": 260},
                    ]
                }
            ),
            encoding="utf-8",
        )
        return f

    def _fake_quotes(
        self,
        symbols,
        prefer_akshare=False,
        use_ibkr=False,
        use_longport=False,
        crypto_source="auto",
        source_strict=False,
    ):
        data = {
            "TSLA": Quote("TSLA", "Tesla", 500.0, 480.0, 4.17, "USD"),
            "NVDA": Quote("NVDA", "NVIDIA", 120.0, 118.0, 1.69, "USD"),
        }
        return {s: data[s] for s in symbols if s in data}, {}, []

    def test_report_md(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(cli.prices, "get_quotes", self._fake_quotes)
        out = _run(
            capsys, "report", "--file", str(self._watchlist(tmp_path)), "-f", "md"
        )
        assert "# 自选监控阈值报告" in out
        assert "触发 1" in out
        assert "### 科技" in out
        assert "### 美股" in out
        assert "🔴 突破上限 II" in out
        assert "距上限I%" in out

    def test_report_json(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(cli.prices, "get_quotes", self._fake_quotes)
        out = _run(
            capsys, "report", "--file", str(self._watchlist(tmp_path)), "-f", "json"
        )
        data = json.loads(out)
        assert data["summary"]["total"] == 2
        assert data["summary"]["triggered"] == 1
        assert data["summary"]["by_list"]["科技"]["total"] == 2
        assert len(data["triggered"]) == 1
        assert data["triggered"][0]["symbol"] == "TSLA"

    def test_report_csv(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(cli.prices, "get_quotes", self._fake_quotes)
        out = _run(
            capsys, "report", "--file", str(self._watchlist(tmp_path)), "-f", "csv"
        )
        assert out.startswith("\ufefflists,")
        assert "TSLA" in out
        assert "科技、美股" in out

    def test_report_output_file(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(cli.prices, "get_quotes", self._fake_quotes)
        out_f = tmp_path / "report.md"
        out = _run(
            capsys,
            "report",
            "--file",
            str(self._watchlist(tmp_path)),
            "-f",
            "md",
            "-o",
            str(out_f),
        )
        assert "报告已写入" in out
        assert "# 自选监控阈值报告" in out_f.read_text(encoding="utf-8")

    def test_report_keeps_unparseable_symbol_in_list_group(
        self, tmp_path, capsys, monkeypatch
    ):
        """无法解析的代码保留原始大小写; 列表分组不能因归一化键不同而丢行."""
        monkeypatch.setattr(
            cli.prices, "get_quotes", lambda symbols, **kw: ({}, {}, [])
        )
        f = tmp_path / "w.json"
        f.write_text(
            json.dumps({"watchlist": [{"symbol": "bad.zz", "lists": ["X"]}]}),
            encoding="utf-8",
        )
        out = _run(capsys, "report", "--file", str(f), "-f", "json")
        data = json.loads(out)
        assert data["summary"]["total"] == 1
        assert [r["symbol"] for r in data["by_list"]["X"]] == ["bad.zz"]

    def test_report_scope_filter(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(cli.prices, "get_quotes", self._fake_quotes)
        out = _run(
            capsys,
            "report",
            "--file",
            str(self._watchlist(tmp_path)),
            "-f",
            "json",
            "-w",
            "美股",
        )
        data = json.loads(out)
        assert data["scope"] == "美股"
        assert data["summary"]["total"] == 1
        assert data["summary"]["by_list"] == {"美股": {"total": 1, "triggered": 1}}
        assert list(data["by_list"].keys()) == ["美股"]

    def test_report_comma_separated_scope(self, tmp_path, capsys, monkeypatch):
        """-w 支持逗号分隔多个列表; 不得把它们当成一个假列表名."""
        monkeypatch.setattr(cli.prices, "get_quotes", self._fake_quotes)
        out = _run(
            capsys,
            "report",
            "--file",
            str(self._watchlist(tmp_path)),
            "-f",
            "json",
            "-w",
            "科技,美股",
        )
        data = json.loads(out)
        assert data["summary"]["total"] == 2
        # 分组应为真实的两个列表, 而不是 "科技,美股"
        assert set(data["summary"]["by_list"]) == {"科技", "美股"}
        assert set(data["by_list"]) == {"科技", "美股"}


class TestSnapshotJson:
    def test_snapshot_json_serializable(self):
        view = pd.DataFrame(
            [
                {
                    "symbol": "AAPL",
                    "name": "Apple",
                    "market": "美股",
                    "currency": "USD",
                    "price": 150.0,
                    "change_pct": 1.35,
                    "quantity": 10.0,
                    "avg_cost": 120.0,
                    "market_value": 1500.0,
                    "cost": 1200.0,
                    "pnl": 300.0,
                    "pnl_pct": 0.25,
                    "today_pnl": None,
                }
            ]
        )
        wview = pd.DataFrame(
            [
                {
                    "symbol": "TSLA",
                    "price": 500.0,
                    "upper_1": 420.0,
                    "status": "🟠 突破上限 I",
                    "triggered": True,
                }
            ]
        )
        summary = {
            "total_value": 1500.0,
            "total_cost": 1200.0,
            "total_pnl": 300.0,
            "total_pnl_pct": 0.25,
            "cost_coverage": 1.0,
            "today_pnl": None,
            "by_market": pd.Series({"美股": 1500.0}),
            "by_currency": pd.Series({"USD": 1500.0}),
        }
        payload = snapshot_json("CNY", view, summary, wview, ["汇率缺失: HKD"])
        s = json.dumps(payload, ensure_ascii=False)
        assert "NaN" not in s
        data = json.loads(s)
        assert data["holdings"][0]["symbol"] == "AAPL"
        assert data["triggered"][0]["status"] == "🟠 突破上限 I"
        assert data["summary"]["total_value"] == 1500.0
        assert data["issues"] == ["汇率缺失: HKD"]
        assert data["summary"]["cost_coverage"] == 1.0


class TestExportCli:
    """export 子命令: 导出快照为 CSV / JSON / Markdown 报表."""

    def _portfolio(self, tmp_path):
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps(
                {
                    "base_currency": "CNY",
                    "holdings": [
                        {"symbol": "AAPL", "quantity": 10, "avg_cost": 180},
                        {"symbol": "600519.SS", "quantity": 100, "avg_cost": 1500},
                    ],
                }
            ),
            encoding="utf-8",
        )
        return f

    def _watchlist(self, tmp_path):
        f = tmp_path / "w.json"
        f.write_text(json.dumps({"watchlist": []}), encoding="utf-8")
        return f

    def _fake_quotes(
        self,
        symbols,
        prefer_akshare=False,
        use_ibkr=False,
        use_longport=False,
        crypto_source="auto",
        source_strict=False,
    ):
        data = {
            "AAPL": Quote("AAPL", "Apple", 200.0, 195.0, 2.56, "USD"),
            "600519.SS": Quote("600519.SS", "贵州茅台", 1600.0, 1580.0, 1.27, "CNY"),
        }
        return {s: data[s] for s in symbols if s in data}, {}, []

    def _fake_fx(self, base, currencies, use_ibkr=False):
        # 1 USD = 7.2 CNY, 1 CNY = 1 CNY
        rates = {"CNY": 1.0, "USD": 7.2}
        return {c: rates[c] for c in currencies if c in rates}, []

    def _patch(self, monkeypatch):
        monkeypatch.setattr(cli.prices, "get_quotes", self._fake_quotes)
        monkeypatch.setattr("tracker.services.snapshot.get_fx_rates", self._fake_fx)

    def test_export_json(self, tmp_path, capsys, monkeypatch):
        self._patch(monkeypatch)
        out = _run(
            capsys,
            "export",
            "-f",
            "json",
            "--portfolio",
            str(self._portfolio(tmp_path)),
            "--watchlist-file",
            str(self._watchlist(tmp_path)),
        )
        data = json.loads(out)
        assert data["base_currency"] == "CNY"
        assert len(data["holdings"]) == 2
        assert data["holdings"][0]["symbol"] in ("AAPL", "600519.SS")
        assert data["summary"]["total_value"] is not None

    def test_export_csv(self, tmp_path, capsys, monkeypatch):
        self._patch(monkeypatch)
        out = _run(
            capsys,
            "export",
            "-f",
            "csv",
            "--portfolio",
            str(self._portfolio(tmp_path)),
            "--watchlist-file",
            str(self._watchlist(tmp_path)),
        )
        assert out.startswith("\ufeffsymbol,")
        assert "AAPL" in out
        assert "600519.SS" in out

    def test_export_md(self, tmp_path, capsys, monkeypatch):
        self._patch(monkeypatch)
        out = _run(
            capsys,
            "export",
            "-f",
            "md",
            "--portfolio",
            str(self._portfolio(tmp_path)),
            "--watchlist-file",
            str(self._watchlist(tmp_path)),
        )
        assert "# 投资组合快照" in out
        assert "## 持仓明细" in out
        assert "AAPL" in out
        assert "## 市场分布" in out

    def test_export_output_file(self, tmp_path, capsys, monkeypatch):
        self._patch(monkeypatch)
        out_f = tmp_path / "snapshot.json"
        out = _run(
            capsys,
            "export",
            "-f",
            "json",
            "-o",
            str(out_f),
            "--portfolio",
            str(self._portfolio(tmp_path)),
            "--watchlist-file",
            str(self._watchlist(tmp_path)),
        )
        assert "快照已导出" in out
        data = json.loads(out_f.read_text(encoding="utf-8"))
        assert len(data["holdings"]) == 2

    def test_export_base_override(self, tmp_path, capsys, monkeypatch):
        self._patch(monkeypatch)
        out = _run(
            capsys,
            "export",
            "-f",
            "json",
            "--base",
            "USD",
            "--portfolio",
            str(self._portfolio(tmp_path)),
            "--watchlist-file",
            str(self._watchlist(tmp_path)),
        )
        data = json.loads(out)
        assert data["base_currency"] == "USD"


class TestSnapshotCryptoMixed:
    """加密货币与股票混合组合的快照 (离线: mock 行情与汇率)."""

    def _portfolio(self, tmp_path):
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps(
                {
                    "base_currency": "CNY",
                    "holdings": [
                        {"symbol": "AAPL", "quantity": 10, "avg_cost": 180},
                        {"symbol": "BTC-USD", "quantity": 0.5, "avg_cost": 30000},
                    ],
                }
            ),
            encoding="utf-8",
        )
        return f

    def _watchlist(self, tmp_path):
        f = tmp_path / "w.json"
        f.write_text(
            json.dumps(
                {
                    "watchlist": [
                        {
                            "symbol": "ETH-USD",
                            "lists": ["加密货币"],
                            "upper_1": 3000,
                            "upper_2": 3500,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        return f

    def _fake_quotes(
        self,
        symbols,
        prefer_akshare=False,
        use_ibkr=False,
        use_longport=False,
        crypto_source="auto",
        source_strict=False,
    ):
        data = {
            "AAPL": Quote("AAPL", "Apple", 200.0, 195.0, 2.56, "USD"),
            "BTC-USD": Quote("BTC-USD", None, 60000.0, 58000.0, 3.45, "USD"),
            "ETH-USD": Quote("ETH-USD", None, 3200.0, 3100.0, 3.23, "USD"),
        }
        return {s: data[s] for s in symbols if s in data}, {}, []

    def _fake_fx(self, base, currencies, use_ibkr=False):
        rates = {"CNY": 1.0, "USD": 7.2}
        return {c: rates[c] for c in currencies if c in rates}, []

    def _patch(self, monkeypatch):
        monkeypatch.setattr(cli.prices, "get_quotes", self._fake_quotes)
        monkeypatch.setattr("tracker.services.snapshot.get_fx_rates", self._fake_fx)

    def test_snapshot_json_mixed_crypto_stock(self, tmp_path, capsys, monkeypatch):
        self._patch(monkeypatch)
        out = _run(
            capsys,
            "snapshot",
            "--json",
            "--portfolio",
            str(self._portfolio(tmp_path)),
            "--watchlist-file",
            str(self._watchlist(tmp_path)),
        )
        data = json.loads(out)
        # 序列化干净: 无 NaN 字面量
        assert "NaN" not in out
        by_sym = {h["symbol"]: h for h in data["holdings"]}
        assert set(by_sym) == {"AAPL", "BTC-USD"}
        assert by_sym["BTC-USD"]["market"] == "加密货币"
        # BTC: 0.5 * 60000 * 7.2 = 216000; AAPL: 10 * 200 * 7.2 = 14400
        assert by_sym["BTC-USD"]["market_value"] == 216000.0
        assert by_sym["AAPL"]["market_value"] == 14400.0
        assert data["summary"]["total_value"] == 230400.0
        assert data["summary"]["by_market"]["加密货币"] == 216000.0
        assert data["summary"]["by_currency"] == {"USD": 230400.0}
        assert data["issues"] == []

    def test_snapshot_mixed_crypto_watchlist_trigger(
        self, tmp_path, capsys, monkeypatch
    ):
        """ETH 现价 3200 介于 upper_1 (3000) 与 upper_2 (3500) 之间 → 触发上限 I."""
        self._patch(monkeypatch)
        out = _run(
            capsys,
            "snapshot",
            "--json",
            "--portfolio",
            str(self._portfolio(tmp_path)),
            "--watchlist-file",
            str(self._watchlist(tmp_path)),
        )
        data = json.loads(out)
        assert data["triggered"][0]["symbol"] == "ETH-USD"
        assert "上限 I" in data["triggered"][0]["status"]

    def test_snapshot_text_mixed_outputs_crypto_rows(
        self, tmp_path, capsys, monkeypatch
    ):
        """文本快照: 持仓表含 BTC-USD, 市场分布含「加密货币」."""
        self._patch(monkeypatch)
        out = _run(
            capsys,
            "snapshot",
            "--portfolio",
            str(self._portfolio(tmp_path)),
            "--watchlist-file",
            str(self._watchlist(tmp_path)),
        )
        assert "BTC-USD" in out
        assert "加密货币" in out
        assert "浮动盈亏" in out

    def test_export_md_mixed(self, tmp_path, capsys, monkeypatch):
        """混合组合导出 Markdown: 市场分布与加密货币行都在."""
        self._patch(monkeypatch)
        out = _run(
            capsys,
            "export",
            "-f",
            "md",
            "--portfolio",
            str(self._portfolio(tmp_path)),
            "--watchlist-file",
            str(self._watchlist(tmp_path)),
        )
        assert "BTC-USD" in out
        assert "加密货币" in out

    def test_portfolio_add_crypto_normalizes_input(self, tmp_path, capsys, monkeypatch):
        """portfolio add BTCUSD → 存储为 Yahoo 规范格式 BTC-USD, 且组合里股票共存."""
        f = tmp_path / "p2.json"
        f.write_text(
            json.dumps({"base_currency": "CNY", "holdings": []}), encoding="utf-8"
        )
        _run(
            capsys,
            "portfolio",
            "add",
            "BTCUSD",
            "--portfolio",
            str(f),
            "--quantity",
            "0.5",
            "--avg-cost",
            "30000",
        )
        _run(
            capsys,
            "portfolio",
            "add",
            "600519.SS",
            "--portfolio",
            str(f),
            "--quantity",
            "100",
            "--avg-cost",
            "1500",
        )
        holdings = _load(f)["holdings"]
        assert {h["symbol"] for h in holdings} == {"BTC-USD", "600519.SS"}
        assert holdings[0]["quantity"] == 0.5

    def test_watchlist_add_crypto_thresholds(self, tmp_path, capsys, monkeypatch):
        """watchlist add 无分隔符 ETHUSD → 归一为 ETH-USD 并保存两级阈值."""
        f = tmp_path / "w2.json"
        f.write_text(json.dumps({"watchlist": []}), encoding="utf-8")
        _run(
            capsys,
            "watchlist",
            "add",
            "ETHUSD",
            "--file",
            str(f),
            "--list",
            "加密货币",
            "--upper1",
            "3000",
            "--upper2",
            "3500",
        )
        e = _load(f)["watchlist"][0]
        assert e["symbol"] == "ETH-USD"
        assert e["upper_1"] == 3000.0
        assert e["upper_2"] == 3500.0

    def test_watchlist_import_longport_merges(self, tmp_path, capsys, monkeypatch):
        """import-longport: 归一代码按 lists 并集合并, 已有阈值保留; 跳过项报告."""
        from types import SimpleNamespace
        from tracker.cli import watchlist as wl_cli

        groups = [
            SimpleNamespace(
                name="科技",
                securities=[
                    SimpleNamespace(
                        symbol="700.HK", name="腾讯", watched_price=None
                    ),
                    SimpleNamespace(
                        symbol="TAP.A.US", name="TAP A", watched_price=100
                    ),
                    SimpleNamespace(symbol="SAP.DE", name="SAP", watched_price=None),
                ],
            )
        ]
        monkeypatch.setattr(
            wl_cli, "load_watchlist", lambda path=None: _load(path)
        )
        monkeypatch.setattr(
            "tracker.longport.fetch_watchlist_groups", lambda cfg=None: groups
        )
        f = tmp_path / "w3.json"
        f.write_text(
            json.dumps(
                {
                    "watchlist": [
                        {
                            "symbol": "0700.HK",
                            "lists": ["默认"],
                            "upper_1": 400,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        out = _run(
            capsys,
            "watchlist",
            "import-longport",
            "--file",
            str(f),
        )
        data = _load(f)
        by_sym = {e["symbol"]: e for e in data["watchlist"]}
        assert set(by_sym) == {"0700.HK", "TAP-A"}
        assert by_sym["0700.HK"]["lists"] == ["默认", "科技"]  # 并集
        assert by_sym["0700.HK"]["upper_1"] == 400  # 已有阈值不被清掉
        assert by_sym["TAP-A"]["note"] == "TAP A (长桥关注价 100)"
        assert "SAP.DE" in out  # 跳过原因可见


class TestVersion:
    """--version / -v 全局选项."""

    def test_version_long(self, capsys):
        with pytest.raises(SystemExit) as exc:
            cli.main(["--version"])
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "tracker" in out
        assert cli.VERSION in out

    def test_version_short(self, capsys):
        with pytest.raises(SystemExit) as exc:
            cli.main(["-v"])
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert cli.VERSION in out


class TestParser:
    def test_calendar_months_bounds(self):
        p = cli.build_parser()
        assert p.parse_args(["calendar", "--months", "3"]).months == 3
        for bad in ("0", "13", "abc"):
            with pytest.raises(SystemExit):
                p.parse_args(["calendar", "--months", bad])

    def test_subcommands_parse(self):
        for argv in (
            ["snapshot", "--base", "USD"],
            ["quote", "AAPL"],
            ["quote", "AAPL", "--refresh"],
            ["fundamentals", "AAPL"],
            ["fundamentals", "601398.SS", "--history", "pe", "--months", "60"],
            ["fundamentals", "AAPL", "--filings", "--refresh", "--json"],
            ["watchlist", "list"],
            ["watchlist", "add", "AAPL", "--upper1", "200"],
            ["portfolio", "list"],
            ["portfolio", "add", "AAPL", "--quantity", "10", "--avg-cost", "180"],
            ["portfolio", "remove", "AAPL"],
            ["portfolio", "set-base", "USD"],
            ["export", "-f", "json"],
            ["export", "-f", "csv", "-o", "h.csv"],
            ["export", "-f", "md", "--base", "USD"],
            ["fx", "USD", "CNY"],
            ["history", "AAPL"],
            ["kline", "AAPL"],
            ["kline", "AAPL", "--period", "weekly", "--ma", "10,30", "--refresh"],
            ["kline", "AAPL", "--ratio", "MSFT", "--ratio-fx"],
            ["compare", "AAPL", "MSFT", "--metric", "mcap", "--refresh"],
            ["report", "-f", "md"],
            ["report", "-f", "json", "-w", "科技", "-o", "x.md"],
            ["sync", "--dry-run"],
            ["cache", "info"],
            ["warm"],
            ["warm", "--once", "--quotes-only", "--symbols", "AAPL", "MSFT"],
            ["warm", "--interval", "300", "--calendar-only", "--json"],
        ):
            args = cli.build_parser().parse_args(argv)
            assert callable(args.func)


def test_export_md_pnl_pct_as_percent():
    from tracker.cli.export import _export_md

    view = pd.DataFrame(
        [
            {
                "symbol": "AAPL",
                "name": "Apple",
                "market": "美股",
                "price": 150.0,
                "change_pct": 2.56,
                "quantity": 10,
                "avg_cost": 100.0,
                "market_value": 1500.0,
                "cost": 1000.0,
                "pnl": 500.0,
                "pnl_pct": 0.5,
                "today_pnl": 10.0,
            }
        ]
    )
    summary = {
        "total_value": 1500.0,
        "total_pnl": 500.0,
        "total_pnl_pct": 0.5,
        "today_pnl": 10.0,
    }
    md = _export_md("USD", view, summary, [])
    assert "+50.00%" in md  # 比值按百分数显示


class TestCliJsonFixes:
    def test_records_nan_to_none(self):
        from tracker.cli._common import _records

        df = pd.DataFrame(
            {
                "date": ["2024-01-01"],
                "open": [float("nan")],
                "close": [1.5],
                "volume": [float("nan")],
            }
        )
        text = json.dumps(_records(df))
        assert "NaN" not in text
        assert json.loads(text)[0]["open"] is None


def test_cli_portfolio_add_rejects_non_finite_quantity(tmp_path):
    """--quantity nan/inf 不能静默写入一条缺数量的持仓."""
    from tracker import cli

    p = tmp_path / "p.json"
    for bad in ("nan", "inf"):
        with pytest.raises(SystemExit) as exc:
            cli.main(
                ["portfolio", "add", "AAPL", "--quantity", bad, "--portfolio", str(p)]
            )
        assert exc.value.code == 2
    assert not p.exists()


def test_cli_watchlist_add_nan_threshold_does_not_crash(tmp_path, capsys):
    """CLI float("nan") 合法入参: 写盘前清洗, 不抛 ValueError traceback."""
    from tracker import cli

    p = tmp_path / "w.json"
    p.write_text(json.dumps({"watchlist": []}), encoding="utf-8")
    cli.main(["watchlist", "add", "AAPL", "--file", str(p), "--upper1", "nan"])
    e = json.loads(p.read_text(encoding="utf-8"))["watchlist"][0]
    assert e["symbol"] == "AAPL"
    assert "upper_1" not in e


def _ratio_ohlc(symbol: str, base: float, offset: float = 0.0) -> pd.DataFrame:
    dates = pd.date_range("2025-01-06", periods=5, freq="B")
    return pd.DataFrame(
        {
            "date": dates,
            "open": [base + i + offset - 0.5 for i in range(5)],
            "high": [base + i + offset + 0.5 for i in range(5)],
            "low": [base + i + offset - 1.0 for i in range(5)],
            "close": [base + i + offset for i in range(5)],
            "volume": 100.0,
        }
    )


class TestKlineRatioCli:
    """kline --ratio: 两标的比值画成蜡烛图 (JSON 供 Agent 读取)."""

    def test_ratio_json_uses_ohlc_and_metadata(self, monkeypatch, capsys):
        from tracker import prices

        frames = {"AAA": _ratio_ohlc("AAA", 100.0), "BBB": _ratio_ohlc("BBB", 10.0)}
        monkeypatch.setattr(prices, "get_ohlc", lambda s, **kw: frames[s].copy())
        out = _run(capsys, "kline", "AAA", "--ratio", "BBB", "--json")
        payload = json.loads(out)
        assert payload["symbol"] == "AAA"
        assert payload["ratio"] == {
            "numerator": "AAA",
            "denominator": "BBB",
            "fxAdjusted": False,
            "fxPair": None,
            "fxMissing": False,
        }
        assert payload["bars"] == 5
        row = payload["data"][0]
        # 同日比值: open/close 按对应价相除
        assert row["open"] == pytest.approx(99.5 / 9.5, abs=1e-9)
        assert row["close"] == pytest.approx(100.0 / 10.0, abs=1e-9)

    def test_ratio_fx_adjusts_cross_currency(
        self, monkeypatch, capsys
    ):
        from tracker import fx, prices

        frames = {
            "AAPL": _ratio_ohlc("AAPL", 100.0),
            "0700.HK": _ratio_ohlc("0700.HK", 10.0),
        }
        monkeypatch.setattr(prices, "get_ohlc", lambda s, **kw: frames[s].copy())
        monkeypatch.setattr(
            fx,
            "get_fx_history",
            lambda *a, **kw: pd.DataFrame(
                {"date": [pd.Timestamp("2025-01-01")], "close": [2.0]}
            ),
        )
        out = _run(
            capsys,
            "kline",
            "AAPL",
            "--ratio",
            "0700.HK",
            "--ratio-fx",
            "--json",
        )
        payload = json.loads(out)
        assert payload["ratio"]["fxAdjusted"] is True
        assert payload["ratio"]["fxPair"] == "HKDUSD"
        assert payload["data"][0]["close"] == pytest.approx(100.0 / (10.0 * 2.0))

    def test_ratio_same_symbol_rejected(self, monkeypatch, capsys):
        from tracker import prices

        monkeypatch.setattr(
            prices, "get_ohlc", lambda s, **kw: _ratio_ohlc(s, 100.0)
        )
        with pytest.raises(SystemExit) as exc:
            _run(capsys, "kline", "AAPL", "--ratio", "AAPL", "--json")
        assert exc.value.code == 2


class TestKlinePngCli:
    def test_kline_png_default_file(self, monkeypatch, capsys):
        from tracker import prices
        import tracker.cli.kline as kline_cli

        monkeypatch.setattr(
            prices, "get_ohlc", lambda s, **kw: _ratio_ohlc(s, 100.0)
        )
        out = _run(capsys, "kline", "AAPL", "--png")
        path = kline_cli.VAR_DIR / "kline_AAPL.png"
        assert path.exists()
        assert path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        assert "PNG" in out and str(path) in out

    def test_kline_output_extension_png_auto_detect(self, monkeypatch, capsys, tmp_path):
        from tracker import prices

        monkeypatch.setattr(
            prices, "get_ohlc", lambda s, **kw: _ratio_ohlc(s, 100.0)
        )
        out_file = tmp_path / "custom.png"
        _run(capsys, "kline", "AAPL", "-o", str(out_file))
        assert out_file.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    def test_kline_ratio_png(self, monkeypatch, capsys):
        from tracker import prices
        import tracker.cli.kline as kline_cli

        frames = {"AAA": _ratio_ohlc("AAA", 100.0), "BBB": _ratio_ohlc("BBB", 10.0)}
        monkeypatch.setattr(prices, "get_ohlc", lambda s, **kw: frames[s].copy())
        _run(capsys, "kline", "AAA", "--ratio", "BBB", "--png")
        path = kline_cli.VAR_DIR / "ratio_kline_AAA_BBB.png"
        assert path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    def test_json_takes_precedence_over_png(self, monkeypatch, capsys):
        from tracker import prices
        import tracker.cli.kline as kline_cli

        monkeypatch.setattr(
            prices, "get_ohlc", lambda s, **kw: _ratio_ohlc(s, 100.0)
        )
        out = _run(capsys, "kline", "AAPL", "--json", "--png")
        assert json.loads(out)["symbol"] == "AAPL"
        assert not (kline_cli.VAR_DIR / "kline_AAPL.png").exists()

    def test_index_kline_png(self, monkeypatch, capsys):
        from tracker import prices
        import tracker.cli.index_kline as ik_cli

        monkeypatch.setattr(
            prices, "get_index_history", lambda s, **kw: _ratio_ohlc(s, 100.0)
        )
        out = _run(capsys, "index-kline", "IX.DXY", "--png")
        path = ik_cli.VAR_DIR / "index_kline_IX_DXY.png"
        assert path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        assert "PNG" in out
