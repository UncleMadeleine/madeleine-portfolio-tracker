"""snapshot 子命令: 组合 + 自选快照 (持仓 / 自选提醒 / 阈值触发).

用例层 (services/snapshot.take_snapshot) 负责取数与视图组装;
本模块只负责终端渲染与 argparse, 支持 python -m tracker.cli.snapshot 直跑。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date

import pandas as pd

from .. import nav
from ..services.snapshot import snapshot_json, take_snapshot
from ..services.watchlist import triggered_entries
from ..storage import (
    PORTFOLIO_PATH as DEFAULT_PORTFOLIO,
    CorruptDataError,
    load_portfolio,
)
from ..watchlist import DEFAULT_WATCHLIST, load_watchlist
from ._common import _finish_with_error, _source_strict

WATCH_COLS = [
    "symbol",
    "name",
    "market",
    "currency",
    "metric",
    "price",
    "change_pct",
    "upper_1",
    "upper_2",
    "lower_1",
    "lower_2",
    "base_value",
    "status",
    "dist_upper_1_pct",
    "dist_upper_2_pct",
    "dist_lower_1_pct",
    "dist_lower_2_pct",
    "note",
]


def cmd_snapshot(args) -> None:
    """组合 + 自选快照, 复用本模块的渲染逻辑."""
    run_snapshot(args)


def take_snapshot_from_args(args):
    """按 CLI 参数加载组合/自选并取快照 (snapshot/export 共用)."""
    portfolio = load_portfolio(args.portfolio)
    if args.base:
        portfolio["base_currency"] = args.base.upper()
    watchlist = load_watchlist(args.watchlist_file)
    return take_snapshot(
        portfolio,
        watchlist,
        watch_name=args.watchlist,
        prefer_akshare=args.akshare,
        use_ibkr=args.ibkr,
        use_longport=getattr(args, "longport", False),
        crypto_source=getattr(args, "crypto_source", "auto"),
        source_strict=_source_strict(args),
        include_yield=bool(getattr(args, "yield_ttm", False)),
    )


def run_snapshot(args) -> None:
    base, view, summary, wview, issues = take_snapshot_from_args(args)

    saved_nav = None
    if getattr(args, "save", False):
        if view.empty:
            print("⚠ 无可用持仓数据, 未写入历史净值", file=sys.stderr)
        else:
            try:
                saved_nav = nav.record_from_summary(
                    date.today().isoformat(), base, summary, view, source="snapshot"
                )
                nav.save_rows([saved_nav])
            except Exception as e:  # noqa: BLE001 - 保存历史失败不应拖垮本次快照
                saved_nav = None
                print(f"⚠ 历史净值保存失败: {e}", file=sys.stderr)

    if getattr(args, "json", False):
        print(
            json.dumps(
                snapshot_json(base, view, summary, wview, issues),
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    print(f"\n=== 投资组合快照 ({base}) ===")
    if view.empty:
        print("无可用持仓数据")
    else:
        with pd.option_context(
            "display.float_format",
            "{:,.2f}".format,
            "display.width",
            220,
            "display.max_columns",
            None,
        ):
            print(view.to_string(index=False))
        m = summary
        if m["total_pnl"] is not None:
            note = ""
            cov = m.get("cost_coverage")
            if cov is not None and cov < 1.0:
                note = f"，口径覆盖 {cov:.0%} 市值"
            pct = (
                f" ({m['total_pnl_pct']:+.2%})"
                if m["total_pnl_pct"] is not None
                else ""
            )
            print(f"浮动盈亏: {m['total_pnl']:+,.2f} {base}{pct}{note}")
        if m["today_pnl"] is not None:
            print(f"今日估算: {m['today_pnl']:+,.2f} {base}")
        print("\n市场分布:")
        total = m["total_value"] or 0
        for k, v in m["by_market"].items():
            pct = v / total if total else 0
            print(f"  {k}: {v:,.2f} ({pct:.1%})")
        print("\n币种分布:")
        for k, v in m["by_currency"].items():
            pct = v / total if total else 0
            print(f"  {k}: {v:,.2f} ({pct:.1%})")

    scope_label = f"自选列表: {args.watchlist}" if args.watchlist else "全部自选"
    print(f"\n=== 自选观察 ({scope_label}) ===")
    if wview.empty:
        print("(空)")
    else:
        with pd.option_context(
            "display.float_format",
            "{:,.2f}".format,
            "display.width",
            240,
            "display.max_columns",
            None,
        ):
            cols = list(WATCH_COLS)
            if "dividend_yield_ttm_pct" in wview.columns:
                cols.append("dividend_yield_ttm_pct")
            print(wview.reindex(columns=cols).to_string(index=False))
        trig = triggered_entries(wview)
        if not trig.empty:
            print(f"\n🔔 阈值提醒 ({len(trig)}):")
            for _, r in trig.iterrows():
                metric = r.get("metric") or "price"
                bv = r.get("base_value")
                if metric == "pb" and bv is not None and pd.notna(bv):
                    trigger_text = f"PB {bv:,.2f}"
                elif metric == "mcap" and bv is not None and pd.notna(bv):
                    trigger_text = f"市值 {bv:,.0f} {r['currency']}"
                elif metric == "dividend_yield" and bv is not None and pd.notna(bv):
                    trigger_text = f"TTM 股息率 {bv:.2f}%"
                else:
                    trigger_text = f"现价 {r['price']:,.2f} {r['currency']}"
                print(f"  {r['symbol']} {r['status']} {trigger_text}")

    if issues:
        print("\n⚠ 问题:")
        for i in issues:
            print(f"  - {i}")

    if saved_nav is not None:
        print(
            f"\n📈 历史净值已保存: {saved_nav['day']} "
            f"({saved_nav['total_value']:,.2f} {base})"
        )


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="投资组合命令行快照 (持仓 + 自选)")
    ap.add_argument("--portfolio", default=str(DEFAULT_PORTFOLIO))
    ap.add_argument(
        "--watchlist-file", default=str(DEFAULT_WATCHLIST), help="watchlist.json 路径"
    )
    ap.add_argument("--watchlist", default=None, help="只查看某个子自选列表 (默认全部)")
    ap.add_argument("--base", default=None, help="覆盖基础货币, 如 USD")
    ap.add_argument("--akshare", action="store_true", help="A股/港股优先走 akshare")
    ap.add_argument(
        "--ibkr", action="store_true", help="优先使用 IBKR 行情 (需 IB Gateway)"
    )
    ap.add_argument(
        "--yield",
        dest="yield_ttm",
        action="store_true",
        help=(
            "自选表附带 TTM 股息率列 "
            "(源顺序沿用「实时行情」链, 6h 缓存)"
        ),
    )
    ap.add_argument("--json", action="store_true", help="输出 JSON 而非表格")
    ap.add_argument("--save", action="store_true", help="同时把本次快照写入历史净值")
    args = ap.parse_args(argv)
    try:
        run_snapshot(args)
    except CorruptDataError as e:
        # 与主 CLI (tracker.cli.main) 口径一致: 数据文件损坏给可读错误 + 退出码 2,
        # 而非裸 traceback (docstring 宣传支持 python -m tracker.cli.snapshot 直跑)
        _finish_with_error(str(e))


if __name__ == "__main__":
    main()
