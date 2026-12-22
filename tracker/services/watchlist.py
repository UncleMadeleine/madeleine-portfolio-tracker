"""自选股用例层: 条目查询 + 视图组装 + 取数用例.

- 条目查询 (list_names / merge_entries / entries_for) 是纯函数,
  输入 load_watchlist() 产出的 dict, 不做 I/O。
- 视图组装 (build_watchlist_view / sort_watchlist / triggered_entries)
  消费 (entries, quotes), 不做 I/O。
- fetch_watchlist_view 是用例: 取数 (providers) → 规则 → 视图,
  被 cli/watchlist (list) 与 cli/report 复用。
"""

from __future__ import annotations

import math

import pandas as pd

from .. import prices
from ..providers.base import Quote
from ..storage import dedupe_watch_entries, parse_lists, normalize_watch_entry
from ..symbols import parse

from ..rules import (
    METRIC_DIVIDEND_YIELD,
    METRIC_MCAP,
    METRIC_PB,
    STATUS_NO_DATA,
    STATUS_RANK,
    STATUS_WITHIN,
    entry_book_value,
    entry_dividend_yield,
    entry_market_cap,
    evaluate_thresholds,
    metric_for_entry,
    metric_value_for_quote,
    parse_thresholds,
)

# 自选视图的固定列顺序: pandas 从逐行 dict 并集推列, 不同市场/范围里
# 首个出现的 metric/threshold 组合不同 (pb/mcap/股息率) 或带不带 dist 列,
# 会让同一张表切换「自选范围」后表头顺序漂移. 构造完统一按此顺序重排.
_WATCHLIST_COLUMN_ORDER = (
    "symbol",
    "name",
    "market",
    "currency",
    "metric",
    "price",
    "change_pct",
    "source",
    "upper_1",
    "upper_2",
    "lower_1",
    "lower_2",
    "status",
    "note",
    "dist_upper_1_pct",
    "dist_upper_2_pct",
    "dist_lower_1_pct",
    "dist_lower_2_pct",
    "dividend_yield_ttm_pct",
    "book_value",
    "base_value",
    "market_cap",
    "triggered",
)


def list_names(data: dict) -> list[str]:
    names: list[str] = []
    for e in (data or {}).get("watchlist", []):
        # lists 可能是手写/第三方写入的逗号分隔字符串: 不过 parse_lists 的话
        # 这里会按字符迭代 ("科技" → ["科","技"]), 过滤静默失效
        for n in parse_lists(e.get("lists", [])):
            if n and n not in names:
                names.append(n)
    return names or ["默认"]


def merge_entries(data: dict) -> list[dict]:
    """全部条目 (扁平, 一个代码一条).

    按归一后的 symbol 去重 (合并语义与 save_watchlist/load_watchlist 一致):
    外部编辑/旧文件可能在同代码上留多条, 读路径若不去重会把同一提醒重复
    计数 (report/snapshot/UI 均放大)。
    """
    entries = [
        e for e in (data or {}).get("watchlist", []) if str(e.get("symbol", "")).strip()
    ]
    return dedupe_watch_entries(entries)


def entries_for(data: dict, name: str | None = None) -> list[dict]:
    """按所属列表过滤条目; name 为空返回全部.

    name 支持逗号分隔多个列表 (与 add --list 一致), 命中任一即返回.
    返回前按代码去重 (合并语义同 save_watchlist), 避免外部编辑造成的
    同代码多条在过滤后依然重复计数。
    """
    if not name:
        return merge_entries(data)
    names = set(parse_lists(name))
    if not names:
        return merge_entries(data)
    matched = [
        e
        for e in (data or {}).get("watchlist", [])
        # lists 未归一 (字符串) 时按字符迭代会让 names & set("科技") 永远空集,
        # 过滤静默失效 —— 统一过 parse_lists
        if names & set(parse_lists(e.get("lists", [])))
    ]
    return dedupe_watch_entries(matched)


def entry_market(entry: dict) -> str | None:
    """条目按代码解析出的市场标签 (如 港股/美股/A股/B股/加密货币); 无法解析返回 None.

    页面顶部「市场分组」用这个口径, 与条目可自由编辑的 ``lists`` 分组无关。
    """
    sym = str((entry or {}).get("symbol") or "").strip()
    if not sym:
        return None
    try:
        return parse(sym).market_label
    except Exception:
        return None


def market_names(data: dict) -> list[str]:
    """自选条目实际覆盖的市场标签 (按首次出现顺序去重).

    只统计能解析出市场的条目; 不读取 ``lists``, 因此用户自由分组名
    (科技/新股/监控...) 不会出现在页面顶部市场下拉里。
    """
    names: list[str] = []
    for e in merge_entries(data):
        label = entry_market(e)
        if label and label not in names:
            names.append(label)
    return names


def entries_for_market(data: dict, name: str | None = None) -> list[dict]:
    """按代码所属市场分组过滤条目; name 为空返回全部.

    与 ``entries_for`` (按 lists 自由分组过滤) 独立: 顶部下拉用本函数,
    CLI ``--watchlist``/导入等仍按 lists 过滤。无法解析市场的代码只出现在
    「全部」范围里。
    """
    entries = merge_entries(data)
    if not name:
        return entries
    return [e for e in entries if entry_market(e) == name]


def _note_str(v) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return ""
    return str(v)


def build_watchlist_view(
    entries, quotes: dict[str, Quote], *, include_yield: bool = False
) -> tuple[pd.DataFrame, list[str]]:
    """条目 + 行情 → 视图.

    metric 决定基准值: price=现价 (默认), pb=现价/每股净资产, mcap=总市值
    (当地货币), dividend_yield=TTM 股息率 (百分数)。基本面条目的数据优先级:
    条目手写 (离线可用) > 行情自带 (长桥/akshare 实时口径) > fundamentals
    数据源 (yfinance, 磁盘缓存 6h); 该优先级与有无阈值无关 (仅跟踪条目同样
    按此取值并回落 BVPS/市值列)。指标缺失时 (crypto/无数据源) 不判状态,
    记 issue 并保留配置列, 阈值列留空。

     fundamentals 拉取只发生在带阈值的 pb/mcap 条目上 (不为观察条目发请求)。
     TTM 股息率来自 valuation.fetch_dividend_yields (与「基本面」页同源,
     源顺序沿用 settings.source_order.<domain>.quote (无股息率的源自动跳过), 6h 缓存):
     默认只为 ``metric=dividend_yield`` 的条目取数; 传
     ``include_yield=True`` 时才给整张自选表补 ``dividend_yield_ttm_pct`` 列
     (CLI ``--yield`` / 页面勾选), 避免默认给几百只观察条目发基本面请求。
    """
    rows: list[dict] = []
    issues: list[str] = []
    # 条目先统一归一 (symbol 规范化 + 旧阈值键迁移 + 权威 type), 后续键与
    # 查找均以归一后的 symbol 为准 (别名 600519.SH → 600519.SS 不会取不到数)
    norm_entries = [
        ne
        for ne in (normalize_watch_entry(dict(e)) for e in entries)
        if str(ne.get("symbol", "")).strip()
    ]
    # TTM 股息率列 / 阈值: 先批量取数 (与「基本面」页同源, 6h 缓存)。
    # 只为真正需要的代码发请求: metric=dividend_yield 的条目始终取;
    # include_yield=True 时才给全部合法代码补展示列; 条目手写值优先, 不取数。
    need_yield_column = include_yield or any(
        metric_for_entry(ne) == METRIC_DIVIDEND_YIELD for ne in norm_entries
    )
    yield_symbols: list[str] = []
    for ne in norm_entries:
        if not (include_yield or metric_for_entry(ne) == METRIC_DIVIDEND_YIELD):
            continue
        if entry_dividend_yield(ne) is not None:
            continue
        raw = str(ne.get("symbol", "")).strip()
        try:
            symbol = parse(raw).yahoo
        except ValueError:
            continue
        # 行情都缺失的行主表会标「无数据」, 没必要再为它发基本面请求
        if symbol in quotes and symbol not in yield_symbols:
            yield_symbols.append(symbol)
    dividend_yields: dict[str, float | None] = {}
    if yield_symbols:
        from .. import valuation

        try:
            dividend_yields = valuation.fetch_dividend_yields(yield_symbols)
        except Exception:  # noqa: BLE001 - 股息率失败不阻断自选主流程
            dividend_yields = {}
    # 基本面兜底 (PB→BVPS / mcap→总市值): 只收集真正需要的代码, 按指标分桶,
    # 无阈值仅跟踪的条目不在此列 (不为观察条目发基本面请求)
    fund_syms = {
        str(ne["symbol"]).strip()
        for ne in norm_entries
        if metric_for_entry(ne) in (METRIC_PB, METRIC_MCAP)
        and any(v is not None for v in parse_thresholds(ne).values())
    }
    book_values: dict[str, float | None] = {}
    market_caps: dict[str, float | None] = {}

    # 已取过基本面的 (指标, 代码): 同一指标同代码只发一次请求 (进程内去重);
    # 两种指标各记各的 (PB 命中不得阻止 mcap 取数)
    fundamentals_done: set[tuple[str, str]] = set()

    def _fetch_fundamentals(metric: str, yahoo: str) -> None:
        """行情/条目均无该指标数据时批量拉取 (一次一批, 按指标+代码去重)."""
        if (metric, yahoo) in fundamentals_done:
            return
        fundamentals_done.add((metric, yahoo))
        from .. import fundamentals

        pool = book_values if metric == METRIC_PB else market_caps
        # 只缺**该指标**的代码才发请求: fund_syms 是 pb∪mcap 的并集, 原来
        # 不按指标过滤, 处理一个 pb 条目时会把 mcap-only 的代码也拿去求 BVPS
        # (反之亦然) —— 白发请求, 还多受一份限流
        wanted = {
            str(ne["symbol"]).strip()
            for ne in norm_entries
            if metric_for_entry(ne) == metric
            and any(v is not None for v in parse_thresholds(ne).values())
        }
        missing = [s for s in fund_syms if s not in pool and s in wanted]
        if not missing:
            return
        fetcher = (
            fundamentals.fetch_book_values
            if metric == METRIC_PB
            else fundamentals.fetch_market_caps
        )
        pool.update(fetcher(missing))

    for e in norm_entries:
        raw = str(e.get("symbol", "")).strip()
        try:
            p = parse(raw)
        except ValueError as err:
            # 与取数层 (orchestration._parse_all) 的错误格式保持一致
            # (symbol: 原因), 供 fetch_watchlist_view 拼接时去重
            issues.append(f"{raw}: {err}")
            # 不静默丢弃: 代码无法解析也在主表留一行, 否则监控数量悄悄变少
            # 而用户无从发现 (实测出现过 696→694 无人知晓)。符号用原始输入,
            # 名称用条目手写名 (离线可用), 价格/涨跌幅全 None → 下游渲染 "-"。
            rows.append(
                {
                    "symbol": raw,
                    "name": e.get("name") or raw,
                    "market": "",
                    "currency": "",
                    "metric": metric_for_entry(e),
                    **parse_thresholds(e),
                    "price": None,
                    "change_pct": None,
                    "status": STATUS_NO_DATA,
                    "note": _note_str(e.get("note")),
                    **(
                        {"dividend_yield_ttm_pct": None}
                        if need_yield_column
                        else {}
                    ),
                }
            )
            continue
        metric = metric_for_entry(e)
        thresholds = parse_thresholds(e)
        has_thresholds = any(v is not None for v in thresholds.values())
        q = quotes.get(p.yahoo)
        # price<=0 与 NaN 一视同仁: 0/负价会让 pb 分支算出 PB=0/负 →
        # evaluate_thresholds 误判「跌破下限」并 triggered=True (providers 注释
        # 明确「0、NaN、负价不能当成有效行情」); 生产链路虽已过滤, 这里补上
        # 与 price 分支 (metric_value_for_quote) 一致的守卫
        if q is None or q.price is None or not math.isfinite(q.price) or q.price <= 0:
            issues.append(f"{p.yahoo}: 行情缺失")
            # 不静默丢弃: 取数失败也在主表留一行占位, 价格/PB 全 None
            # (下游渲染 "-"), 不再从主表消失。STATUS_NO_DATA 不参与
            # 触发统计, 所以不会变成告警噪音, 但用户能看见是哪只。
            rows.append(
                {
                    "symbol": p.yahoo,
                    "name": e.get("name") or (getattr(q, "name", None) or ""),
                    "market": p.market_label,
                    "currency": getattr(q, "currency", None),
                    "metric": metric,
                    "price": None,
                    "change_pct": getattr(q, "change_pct", None),
                    "source": getattr(q, "source", None),
                    **thresholds,
                    "status": STATUS_NO_DATA,
                    "note": _note_str(e.get("note")),
                    **(
                        {"dividend_yield_ttm_pct": None}
                        if need_yield_column
                        else {}
                    ),
                }
            )
            continue
        price = q.price
        base_value = None
        effective_bv = None
        effective_mcap = None
        effective_yield = None
        if include_yield or metric == METRIC_DIVIDEND_YIELD:
            dy = entry_dividend_yield(e)
            if dy is None:
                dy = dividend_yields.get(p.yahoo)
            # 0 是有效值 (不分红), 只排除负值/NaN
            if dy is not None and math.isfinite(dy) and dy >= 0:
                effective_yield = dy
        if metric == METRIC_PB:
            # BVPS 优先级: 条目手写 (离线可用) > 行情自带 (akshare 东财实时
            # 口径, 最准) > fundamentals 数据源 (yfinance 财报, 磁盘缓存 6h)。
            # 优先级与有无阈值无关: 仅跟踪的 pb 条目同样按 手写>行情 取值,
            # 并同样回落 effective_bv (book_value 列), 与预警条目口径一致
            bv = entry_book_value(e)
            if bv is None:
                bv = getattr(q, "book_value", None)
            if bv is None and has_thresholds:
                _fetch_fundamentals(metric, p.yahoo)
                bv = book_values.get(p.yahoo)
            effective_bv = bv
            base_value = (
                price / bv
                if bv is not None and math.isfinite(bv) and bv > 0
                else None
            )
            if base_value is None and has_thresholds:
                issues.append(f"{p.yahoo}: PB 缺失 (无每股净资产数据)")
        elif metric == METRIC_MCAP:
            # 总市值优先级: 条目手写 (离线可用) > 行情自带 (akshare 东财/
            # 长桥实时口径) > fundamentals 数据源 (yfinance, 磁盘缓存 6h)
            mc = entry_market_cap(e)
            if mc is None:
                mc = getattr(q, "market_cap", None)
            if mc is None and has_thresholds:
                _fetch_fundamentals(metric, p.yahoo)
                mc = market_caps.get(p.yahoo)
            effective_mcap = mc
            base_value = (
                mc if mc is not None and math.isfinite(mc) and mc > 0 else None
            )
            if base_value is None and has_thresholds:
                issues.append(f"{p.yahoo}: 市值缺失 (无总市值数据)")
        elif metric == METRIC_DIVIDEND_YIELD:
            # TTM 股息率: 手写值/估值快照数据源, 单位百分数
            base_value = effective_yield
            if base_value is None and has_thresholds:
                issues.append(f"{p.yahoo}: TTM 股息率缺失 (无分红数据)")
        else:
            # price 基准: 直接取行情现值
            base_value = metric_value_for_quote(metric, q)
            if base_value is None and has_thresholds:
                # 现价 <=0 (数据源返回 0/负价): 与 pb/mcap 分支一样记一条 issue,
                # 否则用户无法区分是 crypto 无数据源还是行情异常
                issues.append(f"{p.yahoo}: 现价非正或缺失 ({price})")
        if has_thresholds and base_value is None:
            # 有阈值但指标无数据 (PB/市值缺失): 不判区间内, 标记无数据
            status, dist = STATUS_NO_DATA, {}
        else:
            status, dist = evaluate_thresholds(thresholds, base_value if base_value is not None else price)
        row = {
            "symbol": p.yahoo,
            # 名称优先级与本文件其它字段一致: 条目手写(中文, 离线可用) > 行情自带
            # (yfinance 英文名) > 空。此前只用 q.name，导致报告输出英文名，
            # 下游(如 Hermes 日报脚本)不得不另读一份 watchlist 来补中文名。
            "name": e.get("name") or q.name or "",
            "market": p.market_label,
            "currency": q.currency,
            "metric": metric,
            "price": price,
            "change_pct": q.change_pct,
            "source": getattr(q, "source", None),
            **thresholds,
            "status": status,
            "note": _note_str(e.get("note")),
            **dist,
        }
        if need_yield_column:
            row["dividend_yield_ttm_pct"] = effective_yield
        if metric == METRIC_PB:
            # book_value 列 = 实际参与计算的 BVPS (手写/行情自带/数据源), 而非缓存值
            row["book_value"] = effective_bv
            row["base_value"] = base_value
        elif metric == METRIC_MCAP:
            row["market_cap"] = effective_mcap
            row["base_value"] = base_value
        elif metric == METRIC_DIVIDEND_YIELD:
            row["base_value"] = base_value
        rows.append(row)
    df = pd.DataFrame(rows)
    if not df.empty:
        # 触发 = 越过阈值; 「指标无数据」(如 PB 缺失) 不算触发, 不打扰用户
        df["triggered"] = df["status"].ne(STATUS_WITHIN) & df["status"].ne(
            STATUS_NO_DATA
        )
        df = df.sort_values(
            ["triggered", "symbol"], ascending=[False, True]
        ).reset_index(drop=True)
        ordered = [c for c in _WATCHLIST_COLUMN_ORDER if c in df.columns]
        ordered += [c for c in df.columns if c not in ordered]
        df = df[ordered]
    return df, issues


def triggered_entries(view: pd.DataFrame) -> pd.DataFrame:
    if view.empty or "triggered" not in view.columns:
        return view.iloc[0:0]
    return view[view["triggered"]]


def sort_watchlist(view: pd.DataFrame, mode: str = "default") -> pd.DataFrame:
    if view.empty:
        return view
    if mode == "severity":
        ranked = view.copy()
        ranked["status_rank"] = ranked["status"].map(STATUS_RANK)
        return ranked.sort_values(
            ["status_rank", "symbol"], ascending=[True, True]
        ).drop(columns=["status_rank"])
    if mode == "change_desc":
        return view.sort_values(["change_pct", "symbol"], ascending=[False, True])
    if mode == "change_asc":
        return view.sort_values(["change_pct", "symbol"], ascending=[True, True])
    return view.sort_values(["triggered", "symbol"], ascending=[False, True])


def fetch_watchlist_view(
    entries: list[dict],
    prefer_akshare: bool = False,
    use_ibkr: bool = False,
    use_longport: bool = False,
    crypto_source: str = "auto",
    source_strict: bool = False,
    include_yield: bool = False,
) -> tuple[pd.DataFrame, list[str]]:
    """用例: 取数 (providers) → 阈值规则 → 视图. watchlist list / report 复用."""
    symbols = [str(e["symbol"]) for e in entries]
    quotes, errors, notes = prices.get_quotes(
        symbols,
        prefer_akshare=prefer_akshare,
        use_ibkr=use_ibkr,
        use_longport=use_longport,
        crypto_source=crypto_source,
        source_strict=source_strict,
    )
    wview, wissues = build_watchlist_view(
        entries, quotes, include_yield=include_yield
    )
    # 无法解析的代码会在取数层 (errors) 与视图层 (wissues) 各记一次,
    # 拼接前按出现顺序去重, 避免同一问题重复打扰
    issues = list(
        dict.fromkeys(
            [f"{k}: {v}" for k, v in errors.items()] + wissues + notes
        )
    )
    return wview, issues
