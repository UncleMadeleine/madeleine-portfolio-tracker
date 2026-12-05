"""watchlist 子命令: 自选股管理 (list / add / remove / triggered) 与阈值提醒."""

from __future__ import annotations

import pandas as pd

from .. import importer, prices

from ..services.watchlist import (
    build_watchlist_view,
    entries_for,
    triggered_entries,
)
from ..watchlist import edit_watchlist, load_watchlist, parse_lists
from ._common import (
    _finish_with_error,
    _print_json,
    _records,
    _source_strict,
    _sym,
    normalize_targets,
    parse_symbols_or_fail,
)


# 阈值键 → (取值参数, 清除参数, 展示名); 取值/清除同时出现视为冲突。
_THRESHOLD_ARGS = (
    ("upper_1", "upper1", "clear_upper1", "上限 I"),
    ("upper_2", "upper2", "clear_upper2", "上限 II"),
    ("lower_1", "lower1", "clear_lower1", "下限 I"),
    ("lower_2", "lower2", "clear_lower2", "下限 II"),
)


def _cli_flag(attr: str) -> str:
    """参数属性名 → CLI 旗标 (clear_lower2 → --clear-lower2)."""
    return "--" + attr.replace("_", "-")


def _threshold_args(args) -> tuple[dict[str, float], set[str]]:
    """解析阈值参数 → (待写入值, 待清除键), 非法组合在写盘前报错.

    非正数阈值一律拒绝: 阈值按价格/PB/市值解释, 0/负数都没有意义, 旧行为
    会把它们当成有效阈值写盘 (上限 0 恒触发、下限 0 恒显示 -100%), 污染
    日报与 --json。清空阈值请用显式 --clear-*。
    """
    values: dict[str, float] = {}
    clears: set[str] = set()
    for key, val_attr, clear_attr, label in _THRESHOLD_ARGS:
        val = getattr(args, val_attr, None)
        clear = bool(getattr(args, clear_attr, False))
        if val is not None and clear:
            _finish_with_error(
                f"{_cli_flag(val_attr)} 与 {_cli_flag(clear_attr)} 不能同时使用 ({label})"
            )
        if val is not None:
            if val <= 0:
                _finish_with_error(
                    f"{label} 必须为正数 (收到 {val:g}); 清空请用 {_cli_flag(clear_attr)}"
                )
            values[key] = val
        if clear:
            clears.add(key)
    return values, clears


def watchlist_add(args) -> None:
    """添加代码到自选 (已存在则合并列表与阈值)."""
    if not args.symbols:
        _finish_with_error("请指定要添加的代码, 如: watchlist add AAPL 600519.SS")
    # 阈值参数先校验再进锁: 冲突 (同时设值与清除) / 非正数必须在任何写盘
    # 动作之前退出, 否则 with 块正常退出会把半成品保存。
    values, clears = _threshold_args(args)
    # 先解析再进锁: 全部代码无效时必须在任何写盘动作之前退出。
    # edit_watchlist 的 with 块正常退出时无条件保存, 把校验放在块内
    # 会导致「没有可添加代码」也把 --file 指向的新路径写成空文件。
    parsed, skipped = parse_symbols_or_fail(args.symbols, as_json=args.json)
    # 锁内读-改-写: 读也在临界区内, 并发进程的写入不会被本次全量替换覆盖
    with edit_watchlist(args.file) as data:
        entries = data.setdefault("watchlist", [])
        lists = parse_lists(args.wl_list) if args.wl_list else []
        changed: list[str] = []
        for p in parsed:
            found = next((e for e in entries if _sym(e) == p.yahoo), None)
            if found is None:
                e: dict = {"symbol": p.yahoo, "lists": lists or ["默认"]}
                if args.name is not None:
                    e["name"] = args.name
                if args.metric is not None:
                    e["metric"] = args.metric
                e.update(values)
                if args.note is not None:
                    e["note"] = args.note
                entries.append(e)
                changed.append(f"新增 {p.yahoo}")
            else:
                cur = found.setdefault("lists", [])
                for name in lists:
                    if name not in cur:
                        cur.append(name)
                for key, val in (
                    ("name", args.name),
                    ("metric", args.metric),
                ):
                    if val is not None:
                        found[key] = val
                found.update(values)
                for key in clears:
                    found.pop(key, None)
                if args.note is not None:
                    found["note"] = args.note
                suffix = f" (清除 {', '.join(sorted(clears))})" if clears else ""
                changed.append(f"更新 {p.yahoo}{suffix}")
    if args.json:
        _print_json(
            {"changed": changed, "skipped": skipped, "watchlist": data.get("watchlist", [])}
        )
        return
    print("✅ " + "; ".join(changed))
    for s in skipped:
        print(f"⚠ {s}")


def watchlist_remove(args) -> None:
    """从自选删除代码 (可仅从指定列表移除)."""
    if not args.symbols:
        _finish_with_error("请指定要删除的代码, 如: watchlist remove AAPL")
    with edit_watchlist(args.file) as data:
        targets = normalize_targets(args.symbols)
        # --list 允许多个列表 (逗号分隔, 与 add/entries_for 行为一致);
        # 直接拿原串比对单个列表名会永远匹配不上, 导致静默删不掉
        scope = set(parse_lists(args.wl_list)) if args.wl_list else set()
        remaining: list[dict] = []
        removed: list[str] = []
        for e in data.get("watchlist", []):
            sym = _sym(e)
            if sym in targets:
                if scope:
                    # 仅从指定列表移除; 仍属其他列表则保留
                    cur = e.get("lists") or []
                    keep = [n for n in cur if n not in scope]
                    if len(keep) != len(cur):
                        removed.append(sym)
                        if keep:
                            e["lists"] = keep
                            remaining.append(e)
                        # 已不属于任何列表 → 整体删除 (不入 remaining)
                    else:
                        # 不在指定列表中 → 保留不动
                        remaining.append(e)
                else:
                    removed.append(sym)
            else:
                remaining.append(e)
        data["watchlist"] = remaining
    if args.json:
        _print_json({"removed": removed})
        return
    if removed:
        print(f"✅ 已删除: {', '.join(removed)}")
    else:
        print("未找到可删除的代码 (可能不在自选中)")


def _load_watch_view(args):
    """拉取自选行情并组装视图; 返回 (视图, 触发条目, 问题, 取数提示)."""
    data = load_watchlist(args.file)
    entries = entries_for(data, args.wl_list)
    symbols = [str(e["symbol"]) for e in entries]
    quotes, errors, notes = prices.get_quotes(
        symbols,
        prefer_akshare=args.akshare,
        use_ibkr=args.ibkr,
        use_longport=getattr(args, "longport", False),
        crypto_source=getattr(args, "crypto_source", "auto"),
        source_strict=_source_strict(args),
    )
    wview, wissues = build_watchlist_view(
        entries, quotes, include_yield=bool(getattr(args, "yield_ttm", False))
    )
    trig = triggered_entries(wview)
    # 与 fetch_watchlist_view 一致: 取数层与视图层可能对同一无法解析的代码
    # 各记一次错, 按出现顺序去重
    issues = list(
        dict.fromkeys([f"{k}: {v}" for k, v in errors.items()] + wissues)
    )
    return wview, trig, issues, notes


def _print_trigger_lines(trig: pd.DataFrame) -> None:
    """打印触发条目 (symbol 状态 指标现值), 供 list / triggered 共用."""
    for _, r in trig.iterrows():
        metric = r.get("metric") or "price"
        bv = r.get("base_value")
        if metric == "pb" and bv is not None and pd.notna(bv):
            base = f"PB {bv:,.2f}"
        elif metric == "mcap" and bv is not None and pd.notna(bv):
            base = f"市值 {bv:,.0f} {r['currency']}"
        elif metric == "dividend_yield" and bv is not None and pd.notna(bv):
            base = f"TTM 股息率 {bv:.2f}%"
        else:
            base = f"现价 {r['price']:,.2f} {r['currency']}"
        print(f"  {r['symbol']} {r['status']} {base}")


def watchlist_triggered(args) -> None:
    """只输出到达阈值的自选条目 (符号 + 状态 + 指标现值)."""
    wview, trig, issues, notes = _load_watch_view(args)
    if args.json:
        _print_json(
            {
                "scope": args.wl_list or "全部",
                "count": len(trig),
                "triggered": _records(trig),
                "issues": issues,
                "notes": notes,
            }
        )
        return
    if trig.empty:
        print("自选中暂无阈值触发。")
    else:
        print(f"🔔 阈值提醒 ({len(trig)}):")
        _print_trigger_lines(trig)
    for i in issues:
        print(f"  ⚠ {i}")
    for n in notes:
        print(f"  ℹ {n}")


def watchlist_list(args) -> None:
    """列出自选配置 (可选 --no-quotes 仅展示配置)."""
    data = load_watchlist(args.file)
    entries = entries_for(data, args.wl_list)
    if args.no_quotes:
        if args.json:
            _print_json(
                {
                    "entries": entries,
                    "lists": sorted({n for e in entries for n in e.get("lists", [])}),
                }
            )
            return
        print(f"\n=== 自选配置 ({args.wl_list or '全部'}) ===")
        if not entries:
            print("(空)")
        for e in entries:
            parts = [str(e.get("symbol"))]
            if e.get("lists"):
                parts.append("[" + ",".join(e["lists"]) + "]")
            for k in (
                "metric",
                "upper_1",
                "upper_2",
                "lower_1",
                "lower_2",
                "mcap",
                "market_cap",
                "pb",
            ):
                if e.get(k) is not None:
                    parts.append(f"{k}={e[k]}")
            if e.get("note"):
                parts.append(f"#{e['note']}")
            print("  " + " ".join(parts))
        return

    wview, trig, issues, notes = _load_watch_view(args)
    if args.json:
        _print_json(
            {
                "scope": args.wl_list or "全部",
                "watchlist": _records(wview),
                "triggered": _records(trig),
                "issues": issues,
                "notes": notes,
            }
        )
        return
    print(f"\n=== 自选观察 ({args.wl_list or '全部'}) ===")
    if wview.empty:
        print("(空)")
    else:
        cols = [
            c
            for c in (
                "symbol",
                "name",
                "metric",
                "price",
                "change_pct",
                "base_value",
                "dividend_yield_ttm_pct",
                "status",
                "upper_1",
                "upper_2",
                "lower_1",
                "lower_2",
                "note",
            )
            if c in wview.columns
        ]
        with pd.option_context(
            "display.float_format",
            "{:,.2f}".format,
            "display.width",
            200,
            "display.max_columns",
            None,
        ):
            print(wview[cols].to_string(index=False))
    if not trig.empty:
        print(f"\n🔔 阈值提醒 ({len(trig)}):")
        _print_trigger_lines(trig)
    else:
        print("\n自选中暂无阈值触发。")
    for i in issues:
        print(f"  ⚠ {i}")
    for n in notes:
        print(f"  ℹ {n}")


def watchlist_import_longport(args) -> None:
    """从长桥账户自选分组导入 (归一为 Yahoo 规范代码, 按组名建列表).

    合并语义与持仓导入一致: 已有代码只并列表/补空字段, 其余保留;
    --overwrite 清空现有自选后写入。
    """
    from .. import longport as lp

    try:
        groups = lp.fetch_watchlist_groups()
    except Exception as e:
        _finish_with_error(
            f"{e} (请先完成登录: 运行 tracker longport-login, 或在 UI 导入页长桥标签登录)"
        )
    rows, skipped = lp.watchlist_to_rows(groups)

    if args.dry_run:
        if args.json:
            _print_json(
                {
                    "dry_run": True,
                    "groups": len(groups),
                    "entries": rows,
                    "skipped": skipped,
                }
            )
            return
        print(f"\n=== 长桥账户自选 ({len(groups)} 组, {len(rows)} 个规范代码) ===")
        if rows:
            df = pd.DataFrame(rows)
            df["lists"] = df["lists"].apply(lambda v: ", ".join(v))
            with pd.option_context("display.max_colwidth", 40, "display.width", 160):
                print(df.to_string(index=False))
        else:
            print("(无可导入的自选)")
        for s in skipped:
            print(f"  ⚠ {s}")
        print(
            f"\n(dry-run, 未写入; 导入方式: {'覆盖' if args.overwrite else '追加合并'})"
        )
        return

    # 空导入不写盘: --overwrite 下 rows 为空 (长桥账户无自选/全部被跳过) 时
    # 旧逻辑会把 data["watchlist"] 清空并保存, 相当于静默删掉本地全部自选。
    if not rows:
        if args.json:
            _print_json(
                {
                    "written": args.file,
                    "mode": "覆盖写入" if args.overwrite else "追加合并",
                    "added": [],
                    "updated": [],
                    "total": None,
                    "skipped": skipped,
                    "note": "无可导入的自选, 未修改文件",
                }
            )
            return
        print("(无可导入的自选, 未修改文件)")
        for s in skipped:
            print(f"  ⚠ {s}")
        return

    # 锁内读-改-写: append 模式下读盘也在临界区内, 与并发编辑互不丢失
    # (覆盖模式本就是全量替换, 锁保证不会与别人的写交出错半截)
    with edit_watchlist(args.file) as data:
        if args.overwrite:
            data["watchlist"] = []
        merged, stats = importer.merge_watchlist(
            data.get("watchlist", []),
            rows,
            importer.MODE_OVERWRITE if args.overwrite else importer.MODE_APPEND,
        )
        data["watchlist"] = merged
    verb = "覆盖写入" if args.overwrite else "追加合并"
    if args.json:
        _print_json(
            {
                "written": args.file,
                "mode": verb,
                "added": stats["added"],
                "updated": stats["updated"],
                "total": len(merged),
                "skipped": skipped,
            }
        )
        return

    print(f"\n=== 长桥账户自选 ({len(groups)} 组, {len(rows)} 个规范代码) ===")
    if rows:
        df = pd.DataFrame(rows)
        df["lists"] = df["lists"].apply(lambda v: ", ".join(v))
        with pd.option_context("display.max_colwidth", 40, "display.width", 160):
            print(df.to_string(index=False))
    else:
        print("(无可导入的自选)")
    for s in skipped:
        print(f"  ⚠ {s}")
    print(
        f"\n✅ 已写入 {args.file} ({verb}: 新增 {len(stats['added'])} · "
        f"更新 {len(stats['updated'])}, 共 {len(merged)} 条自选)"
    )


def cmd_watchlist(args) -> None:
    """watchlist 子命令分发: list / add / remove / import-longport / triggered."""
    if args.action == "add":
        watchlist_add(args)
    elif args.action == "remove":
        watchlist_remove(args)
    elif args.action == "import-longport":
        watchlist_import_longport(args)
    elif args.action == "triggered":
        watchlist_triggered(args)
    else:
        watchlist_list(args)
