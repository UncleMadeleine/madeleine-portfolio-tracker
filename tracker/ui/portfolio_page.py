"""「组合」页面 (默认页): 侧边栏持仓/自选编辑 + 主区总览/明细/配置/自选提醒.

从 app.py 拆出: app.py 只做 st.navigation 路由 (每页独立 URL, 刷新不丢页),
本模块承载组合页全部渲染逻辑与行情/汇率缓存.

首屏行情走 stale-while-revalidate (见 _load_quotes): 磁盘缓存 30 分钟内的
旧数据先渲染秒开, 后台线程静默重取, 看门狗片段 (_first_screen_watchdog)
在刷新完成后 rerun 换新; 只有冷启动 (无任何可用缓存) 才阻塞转圈。汇率
同理 (见 _load_fx): akshare/CFETS 冷启 ~10s 的即期查询同样落盘先用后刷。

数据持续更新由两路互补: 看门狗片段 (页面开着) 在磁盘数据临近过期时主动
重取, 用户看到的数据滚动更新; 进程级保温线程 (tracker.services.warm,
app.py 入口调用 ensure_warmers 启动) 在没有任何页面打开时照常刷磁盘缓存,
后来者打开即是新鲜数据。两路共用刷新协调器 (services.warm.start_refresh),
同数据面不并发、失败有节流; CLI `tracker warm` 也复用同一套服务。
"""

from __future__ import annotations

import logging
import math
from datetime import datetime

import pandas as pd
import plotly.express as px
import streamlit as st

from tracker import nav, storage
from tracker.analytics import build_view, summarize
from tracker.storage import (
    CorruptDataError,
    DataFileLocked,
    normalize_watch_entry,
    parse_lists,
)
from tracker.source_order import display_source
from tracker.symbols import parse
from .portfolio_data import (  # noqa: F401 - 兼容再导出
    QUOTE_FRESH_TTL,
    _NAV_SNAPSHOT_KEY,
    QUOTE_STALE_TTL,
    _PLAN_KEY,
    _REFRESH_MIN_INTERVAL,
    _REFRESH_POLL,
    _clear_quote_caches,
    _fetch_quotes_with_progress,
    _first_screen_watchdog,
    _load_fx,
    _load_quotes,
    _load_quotes_cached,
    _plan,
    _plan_data_age,
    _plan_key,
    _plan_needs_periodic_refresh,
    _plan_reset,
    _plan_symbol_count,
    _refresh_period,
    _refresh_state,
    _start_refresh,
    cached_fx,
    cached_quotes,
)
from .portfolio_nav import NAV_RANGES, _render_nav_section  # noqa: F401
from .portfolio_sidebar import render_sidebar
from .portfolio_format import (
    _detail_with_unpriced,
    _holdings_unchanged,
    _merged_issue_lines,
    _norm_sym,
    _pnl_color,
    _selected_symbols,
    _symbol_pie,
    fmt,
)
from tracker.services.watchlist import (
    build_watchlist_view,
    entries_for_market,
    market_names,
    merge_entries,
    sort_watchlist,
    triggered_entries,
)
from tracker.ui import settings as S, theme
from tracker.ui.widgets import STATIC_SELECT_KW
from tracker.ui.issues import render_issue_summary
from tracker.ui.kline_page import set_quick_symbols

WATCHLIST_PATH = storage.WATCHLIST_PATH

# 「按代码」饼图只展示市值前 N 大的代码, 其余合并为「其他」切片
# 饼图内标注占比的阈值: 低于该占比的切片太窄, 标签会互相压字 (改看图例/hover)


def _trigger_summary(trig: pd.DataFrame) -> str:
    """阈值触发摘要: ``跌破下限 I 35 · 跌破下限 II 13`` (一行, 不展开明细)."""
    counts = trig["status"].value_counts()
    return " · ".join(f"{status} {n}" for status, n in counts.items())


def _trigger_rows(trig: pd.DataFrame) -> pd.DataFrame:
    """触发项 → 紧凑表格行 (代码/名称/状态/基准/备注)."""
    rows = []
    for _, r in trig.iterrows():
        metric = r.get("metric") or "price"
        bv = r.get("base_value")
        if metric == "pb" and bv is not None and pd.notna(bv):
            base_txt = f"PB {bv:.2f}"
        elif metric == "mcap" and bv is not None and pd.notna(bv):
            base_txt = (
                f"市值 {bv:,.0f} {r['currency']}"
                if abs(bv) < 1e12
                else f"市值 {bv / 1e12:,.2f}万亿 {r['currency']}"
            )
        elif metric == "dividend_yield" and bv is not None and pd.notna(bv):
            base_txt = f"TTM 股息率 {bv:.2f}%"
        else:
            base_txt = f"现价 {r['price']:,.2f} {r['currency']}"
        rows.append(
            {
                "代码": r["symbol"],
                "名称": r.get("name") or "",
                "状态": r["status"],
                "基准": base_txt,
                "备注": r.get("note") or "",
            }
        )
    return pd.DataFrame(rows)


def _render_trigger_table(trig: pd.DataFrame) -> None:
    """触发明细表: 定高滚动, 避免几十条阈值把页面/弹层撑成几页."""
    if trig.empty:
        return
    data = _trigger_rows(trig)
    st.dataframe(
        data,
        hide_index=True,
        width="stretch",
        height=min(38 + 35 * len(data), 300),
        column_config={
            "代码": st.column_config.TextColumn("代码", width="small"),
            "名称": st.column_config.TextColumn("名称", width="small"),
            "状态": st.column_config.TextColumn("状态", width="medium"),
            "基准": st.column_config.TextColumn("基准", width="small"),
            "备注": st.column_config.TextColumn("备注", width="medium"),
        },
    )


def _post_import() -> None:
    """导入写盘后清行情/汇率缓存, 让新持仓立即取数."""
    _clear_quote_caches()








def _stage_delete_holdings() -> None:
    """删除按钮 on_click: 把本行选中代码暂存, 供下一次脚本 run 弹确认框.

    读取上一轮渲染写入的 ``_selected_holdings`` —— 按钮回调先于脚本
    重跑执行, 此时 dataframe 选择状态仍是用户点击时的值。
    """
    symbols = st.session_state.get("_selected_holdings") or []
    if symbols:
        st.session_state["_delete_holdings_pending"] = list(symbols)


def _stage_delete_watchlist() -> None:
    symbols = st.session_state.get("_selected_watchlist") or []
    if symbols:
        st.session_state["_delete_watchlist_pending"] = list(symbols)


def _stage_refresh(symbols_key: str) -> None:
    """「刷新选中」按钮 on_click: 只记代码, 下一次脚本 run 只回源这几只."""
    symbols = st.session_state.get(symbols_key) or []
    if symbols:
        st.session_state["_refresh_quotes_pending"] = list(symbols)


def _stage_refresh_holdings() -> None:
    _stage_refresh("_selected_holdings")


def _stage_refresh_watchlist() -> None:
    _stage_refresh("_selected_watchlist")


def _clear_delete_holdings() -> None:
    st.session_state.pop("_delete_holdings_pending", None)


def _clear_delete_watchlist() -> None:
    st.session_state.pop("_delete_watchlist_pending", None)


def _consume_context_action() -> None:
    """消费右键菜单的删除操作: 复用现有确认弹窗, 前端不直接落盘.

    trigger 由 theme.inject() 暂存; 这里只把目标代码挂到 pending 槽位, 后续
    表格渲染处的 _confirm_delete_* 弹窗负责确认与锁内读-改-写。
    """
    payload = st.session_state.pop(theme.CONTEXT_ACTION_KEY, None)
    if not isinstance(payload, dict):
        return
    action = str(payload.get("action") or "")
    symbol = _norm_sym(str(payload.get("symbol") or "").strip())
    if not symbol:
        return
    if action == "delete_watchlist":
        st.session_state["_delete_watchlist_pending"] = [symbol]
    elif action == "delete_holdings":
        st.session_state["_delete_holdings_pending"] = [symbol]


_DELETE_CONFIG = {
    "holdings": {
        "warning": "将从组合中删除以下持仓：",
        "noun": "持仓",
        "edit": storage.edit_portfolio,
        "path": lambda: storage.PORTFOLIO_PATH,
        "list_key": "holdings",
        "editor": "holdings_editor",
        "detail": "holdings_detail_select",
        "selected": "_selected_holdings",
        "pending": "_delete_holdings_pending",
        "clear_fx": True,
        "error": "持仓删除失败",
    },
    "watchlist": {
        "warning": "将从自选中删除以下代码：",
        "noun": "自选",
        "edit": storage.edit_watchlist,
        "path": lambda: WATCHLIST_PATH,
        "list_key": "watchlist",
        "editor": "watchlist_editor",
        "detail": "watchlist_detail_select",
        "selected": "_selected_watchlist",
        "pending": "_delete_watchlist_pending",
        "clear_fx": False,
        "error": "自选删除失败",
    },
}


class _NothingToDelete(Exception):
    """右键删除的目标不在已保存文件里 (编辑器新增行尚未保存)."""


def _editor_has_unsaved(key: str) -> bool:
    """侧栏 data_editor 是否有未保存的编辑/新增/删除行."""
    state = st.session_state.get(key)
    if not isinstance(state, dict):
        return False
    return any(
        bool(state.get(k)) for k in ("edited_rows", "added_rows", "deleted_rows")
    )


# 主区自选编辑模式可改的列 (与侧栏编辑器一致; mcap/pb 覆盖键仍不暴露)
_WATCH_MAIN_EDITABLE = (
    "name",
    "lists",
    "metric",
    "upper_1",
    "upper_2",
    "lower_1",
    "lower_2",
    "note",
)
_WATCH_METRIC_OPTIONS = ("price", "pb", "mcap", "dividend_yield")
_WATCH_THRESHOLD_COLS = ("upper_1", "upper_2", "lower_1", "lower_2")
_WATCH_PENDING_EDITS_KEY = "_watchlist_main_pending_edits"


def _watch_cell_blank(v) -> bool:
    """data_editor 清空单元格产生的 None/NaN/空串统一视为空."""
    if v is None:
        return True
    if isinstance(v, str):
        return v.strip() == ""
    try:
        return bool(pd.isna(v))
    except (TypeError, ValueError):
        return False


def _build_main_watchlist_editor_df(
    wview: pd.DataFrame, ordered_entries: list[dict]
) -> pd.DataFrame:
    """只读主表视图 → 主区可编辑表.

    可编辑列取原始 watchlist 条目值 (尤其 name 不能用行情回退名, 否则
    保存时会把行情英文名写盘污染配置), 行情/状态等计算列保留为只读参考。
    """
    df = wview.copy()
    if "lists" not in df.columns:
        pos = list(df.columns).index("name") + 1 if "name" in df.columns else 1
        df.insert(pos, "lists", "")
    entries = list(ordered_entries) + [{}] * max(0, len(df) - len(ordered_entries))

    def col(fn) -> list:
        return [fn(e if isinstance(e, dict) else {}) for e in entries[: len(df)]]

    df["name"] = col(
        lambda e: "" if _watch_cell_blank(e.get("name")) else str(e.get("name"))
    )
    df["lists"] = col(lambda e: ", ".join(parse_lists(e.get("lists"))))
    df["metric"] = df["metric"].astype(str)
    for k in ("upper_1", "upper_2", "lower_1", "lower_2"):
        df[k] = pd.to_numeric(
            pd.Series(col(lambda e, k=k: e.get(k)), index=df.index), errors="coerce"
        )
    df["note"] = col(
        lambda e: "" if _watch_cell_blank(e.get("note")) else str(e.get("note"))
    )
    return df


def _apply_main_watchlist_edits(
    edited_df: pd.DataFrame,
    ordered_entries: list[dict],
    all_entries: list[dict],
) -> list[dict]:
    """主区编辑结果 → 完整 watchlist 条目列表 (保留范围外条目与隐藏键).

    主区编辑模式只允许改阈值/基准/列表/名称/备注, 代码列只读; 范围外条目
    原样保留, 条目里的 pb/mcap 覆盖键与第三方自定义键也不会丢。
    """
    updated: dict[str, dict] = {}
    for i, orig in enumerate(ordered_entries):
        if not isinstance(orig, dict):
            continue
        sym = str(orig.get("symbol") or "").strip()
        key = _norm_sym(sym)
        if not key:
            continue
        r = edited_df.iloc[i].to_dict() if i < len(edited_df) else {}
        e = {
            k: v
            for k, v in orig.items()
            if k not in _WATCH_MAIN_EDITABLE and k != "symbol"
        }
        e["symbol"] = sym
        e["lists"] = parse_lists(r.get("lists"))
        raw_metric = r.get("metric")
        metric = (
            "price"
            if _watch_cell_blank(raw_metric)
            else str(raw_metric).strip().lower()
        )
        e["metric"] = metric if metric in _WATCH_METRIC_OPTIONS else "price"
        for k in ("upper_1", "upper_2", "lower_1", "lower_2"):
            v = r.get(k)
            if _watch_cell_blank(v):
                continue
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(fv):
                e[k] = fv
        for k in ("name", "note"):
            v = r.get(k)
            if not _watch_cell_blank(v):
                e[k] = str(v).strip() if k == "name" else str(v)
        updated[key] = normalize_watch_entry(e)
    out: list[dict] = []
    for entry in all_entries:
        key = _norm_sym(str(entry.get("symbol") or ""))
        out.append(updated.get(key, entry))
    return out


def _watch_editable_equal(col: str, a, b) -> bool:
    """编辑表单元格比较: 空值等价; 阈值按数值比, 文本按字符串比."""
    a_blank, b_blank = _watch_cell_blank(a), _watch_cell_blank(b)
    if a_blank or b_blank:
        return a_blank and b_blank
    if col in _WATCH_THRESHOLD_COLS:
        try:
            return math.isclose(
                float(a), float(b), rel_tol=1e-12, abs_tol=1e-9
            )
        except (TypeError, ValueError):
            return False
    return str(a) == str(b)


def _watch_editable_store(col: str, v):
    """写入 session_state 的待保存值 (只存可序列化的原始值)."""
    if _watch_cell_blank(v):
        return None if col in _WATCH_THRESHOLD_COLS else ""
    if col in _WATCH_THRESHOLD_COLS:
        try:
            fv = float(v)
        except (TypeError, ValueError):
            return None
        return fv if math.isfinite(fv) else None
    return str(v).strip() if col == "name" else str(v)


def _diff_main_watchlist_edits(
    base_df: pd.DataFrame, current_df: pd.DataFrame
) -> dict[str, dict]:
    """当前编辑表相对磁盘基线的改动: {symbol: {col: value}}."""
    pending: dict[str, dict] = {}
    for i in range(min(len(base_df), len(current_df))):
        sym = _norm_sym(str(base_df.iloc[i].get("symbol") or ""))
        if not sym:
            continue
        changes: dict = {}
        for col in _WATCH_MAIN_EDITABLE:
            if col not in base_df.columns:
                continue
            a = base_df.iloc[i].get(col)
            b = current_df.iloc[i].get(col)
            if _watch_editable_equal(col, a, b):
                continue
            changes[col] = _watch_editable_store(col, b)
        if changes:
            pending[sym] = changes
    return pending


def _apply_pending_watchlist_edits(
    df: pd.DataFrame, pending: dict[str, dict]
) -> pd.DataFrame:
    """把 session 里的全屏待保存改动覆盖到编辑表副本上 (只读展示/保存用)."""
    out = df.copy()
    if not pending:
        return out
    for i in range(len(out)):
        sym = _norm_sym(str(out.iloc[i].get("symbol") or ""))
        changes = pending.get(sym)
        if not changes:
            continue
        for col, val in changes.items():
            if col not in out.columns:
                continue
            if col in _WATCH_THRESHOLD_COLS and val is None:
                out.iat[i, out.columns.get_loc(col)] = float("nan")
            elif col in _WATCH_THRESHOLD_COLS:
                try:
                    out.iat[i, out.columns.get_loc(col)] = float(val)
                except (TypeError, ValueError):
                    out.iat[i, out.columns.get_loc(col)] = float("nan")
            else:
                out.iat[i, out.columns.get_loc(col)] = "" if val is None else val
    for k in _WATCH_THRESHOLD_COLS:
        if k in out.columns:
            out[k] = pd.to_numeric(out[k], errors="coerce")
    return out


def _apply_editor_state_to_df(
    df: pd.DataFrame, state
) -> pd.DataFrame:
    """把 data_editor session 状态 (edited_rows) 显式叠加到 DataFrame.

    不依赖返回值的时序 (AppTest / 退出全屏瞬间): edited_rows 是相对当前
    渲染基准的修改, 叠加到传入的基准表上即得最新编辑内容。
    """
    if not isinstance(state, dict):
        return df
    edits = state.get("edited_rows")
    if not isinstance(edits, dict) or not edits:
        return df
    out = df.copy()
    for row_idx, changes in edits.items():
        try:
            i = int(row_idx)
        except (TypeError, ValueError):
            continue
        if i < 0 or i >= len(out) or not isinstance(changes, dict):
            continue
        for col, val in changes.items():
            if col in out.columns:
                out.iat[i, out.columns.get_loc(col)] = val
    for k in _WATCH_THRESHOLD_COLS:
        if k in out.columns:
            out[k] = pd.to_numeric(out[k], errors="coerce")
    return out


def _confirm_delete(kind: str, symbols: list[str]) -> None:
    """删除持仓/自选的公共确认框: 锁内读-改-写, 不改动另一类数据."""
    cfg = _DELETE_CONFIG[kind]
    st.warning(cfg["warning"], icon=":material/warning:")
    st.markdown("、".join(f"**{s}**" for s in symbols))
    if _editor_has_unsaved(cfg["editor"]):
        st.caption(
            "注意: 编辑器里还有未保存的修改, 确认删除后编辑器会重新读盘, "
            "这些修改会一并放弃。"
        )
    c1, c2 = st.columns(2)
    if c1.button("取消", width="stretch", key=f"cancel_delete_{kind}"):
        st.session_state.pop(cfg["pending"], None)
        st.rerun()
    if c2.button(
        "删除",
        type="primary",
        icon=":material/delete:",
        width="stretch",
        key=f"confirm_delete_{kind}",
    ):
        targets = set(symbols)
        removed: set[str] = set()
        try:
            with cfg["edit"](cfg["path"]()) as data:
                rows = data.get(cfg["list_key"], [])
                removed = targets & {
                    _norm_sym(str(row.get("symbol", ""))) for row in rows
                }
                if not removed:
                    # 编辑器里新增、还没点「保存」的行: 磁盘上没有, 不能假删
                    # (块内抛异常 → edit_* 不写盘, 编辑器状态也原样保留)。
                    raise _NothingToDelete
                data[cfg["list_key"]] = [
                    row
                    for row in rows
                    if _norm_sym(str(row.get("symbol", ""))) not in targets
                ]
        except _NothingToDelete:
            st.session_state.pop(cfg["pending"], None)
            st.warning(
                f"{'、'.join(sorted(targets))} 尚未保存到已保存的{cfg['noun']}里; "
                "请直接在编辑器里移除该行, 或先保存再右键删除。"
            )
            return
        except (DataFileLocked, CorruptDataError, OSError) as e:
            st.error(f"{cfg['error']}: {e}")
            return
        _clear_quote_caches(fx=cfg["clear_fx"])
        # data_editor 里可能还留着被删行; 不清会在下次「保存」时写回。
        st.session_state.pop(cfg["editor"], None)
        st.session_state.pop(cfg["detail"], None)
        st.session_state.pop(cfg["selected"], None)
        st.session_state.pop(cfg["pending"], None)
        st.toast(f"已删除 {len(removed)} 个{cfg['noun']}")
        st.rerun()


@st.dialog("删除持仓", on_dismiss=_clear_delete_holdings)
def _confirm_delete_holdings(symbols: list[str]) -> None:
    """从主表选中行删除持仓: 弹窗确认后锁内读-改-写."""
    _confirm_delete("holdings", symbols)


@st.dialog("删除自选", on_dismiss=_clear_delete_watchlist)
def _confirm_delete_watchlist(symbols: list[str]) -> None:
    """从自选主表选中行删除条目: 弹窗确认后锁内读-改-写."""
    _confirm_delete("watchlist", symbols)


def _render_pending_delete_dialogs() -> None:
    """渲染右键删除的确认弹窗 (与当前表格内容无关).

    侧栏编辑器可能只剩未保存的新增行: 磁盘上的持仓/自选为空时页面会在
    表格渲染前提前 ``st.stop()``。此时也必须先把 pending 弹窗挂出来, 让
    Python 端拦截「尚未保存」并提示用户, 而不是静默吞掉右键操作。
    """
    pending_holdings = st.session_state.get("_delete_holdings_pending")
    if pending_holdings:
        _confirm_delete_holdings(list(pending_holdings))
    pending_watchlist = st.session_state.get("_delete_watchlist_pending")
    if pending_watchlist:
        _confirm_delete_watchlist(list(pending_watchlist))





# 净值走势可选区间: label → 回看自然日数 (None = 全部)
def render_portfolio_page() -> None:
    """组合页入口: 侧边栏编辑器 + 主区渲染 (行情一次批量拉取, 持仓/自选共用).

    首屏行情经 _load_quotes 走 stale-while-revalidate: 旧缓存秒渲染 + 后台
    刷新, 不再每次打开都干等网络; 冷启动 (无缓存) 才阻塞拉取。
    """
    # 右键菜单「删除」先转成 pending 目标, 由下方现有确认弹窗处理
    _consume_context_action()
    watch = storage.load_watchlist(WATCHLIST_PATH)
    if not watch.get("watchlist"):
        watch["watchlist"] = []

    settings = storage.load_settings()
    portfolio = storage.load_portfolio(storage.PORTFOLIO_PATH)
    base = portfolio.get("base_currency", "CNY")
    prefer_akshare = settings["prefer_akshare"]
    use_ibkr = settings["use_ibkr"]
    use_ibkr_fx = bool(settings.get("use_ibkr_fx"))
    use_longport = bool(settings.get("use_longport"))
    crypto_source = settings["crypto_source"]

    edited = render_sidebar(portfolio, watch, WATCHLIST_PATH)

    # ---- 顶部: 页头 (数据未就绪也先渲染, 加载期间不空屏) ----
    theme.page_header(
        "组合总览",
        eyebrow="PORTFOLIO OVERVIEW",
        right_html=theme.chip(
            f"更新于 {datetime.now():%m-%d %H:%M}",
            title="免费数据源有延迟 (非美股 15-30 分钟), 仅供参考",
        ),
    )

    holdings = edited.dropna(subset=["symbol"]) if not edited.empty else edited

    all_watch_entries = merge_entries(watch)
    # 右键删除可能来自侧栏编辑器, 与当前表格是否为空/当前范围无关, 且磁盘
    # 数据为空时页面会在下方 st.stop(): 弹窗必须在这里无条件渲染。
    _render_pending_delete_dialogs()
    if holdings.empty and not all_watch_entries:
        # 先清空 K线页「常用」pills 再停: 否则删掉最后一个持仓/自选后, 已打开的
        # K线页仍残留被删代码 (quick_symbols 未更新), 用户点 pill 会查已删除的标的
        set_quick_symbols([])
        st.info(
            "在左侧添加持仓或自选股并保存。支持 A股/港股/美股/德股/荷兰股/英股/加股/澳股/新加坡股/加密货币。"
        )
        st.stop()

    holding_symbols = (
        [str(s) for s in holdings["symbol"].tolist()] if not holdings.empty else []
    )
    # K线页「常用」pills 仍列全部代码 (只传代码, 不触发取数)
    set_quick_symbols(
        list(
            dict.fromkeys(
                holding_symbols + [str(e["symbol"]) for e in all_watch_entries]
            )
        )
    )

    # 市场分组前置到取数之前: 行情只拉「持仓 + 当前市场自选」。自选 600+ 时
    # 全量冷启动既慢又会把 Yahoo 打到限流 (IP 级, 连累 K线页); 选具体市场
    # 只拉该市场。分组按代码解析出的市场标签推导, 与 lists 自由分组无关。
    # 行情磁盘缓存按 symbols 元组命中, 5 分钟内切回原范围秒回。
    scope_names = ["全部"] + market_names(watch)
    scope_counts = {"全部": len(all_watch_entries)}
    for name in scope_names[1:]:
        scope_counts[name] = len(entries_for_market(watch, name))
    # 全屏 = 主区可编辑态; 非全屏只读。退出全屏时若全屏里还有未保存的
    # 修改, session 里的 data_editor 状态仍保留: 非全屏以只读表格展示,
    # 并保留「保存」按钮, 可把刚才全屏中的修改直接落盘。
    watch_edit_epoch = int(st.session_state.get("watchlist_edit_epoch", 0))
    watch_editor_key = f"watchlist_main_editor_{watch_edit_epoch}"
    watch_pending = st.session_state.get(_WATCH_PENDING_EDITS_KEY)
    watch_pending_edit = isinstance(watch_pending, dict) and bool(watch_pending)
    watch_fs = bool(st.session_state.get("watchlist_fullscreen", False))
    watch_locked = watch_fs or watch_pending_edit
    scope = st.selectbox(
        "市场分组",
        scope_names,
        key="watch_scope",
        format_func=lambda n: f"{n} ({scope_counts.get(n, 0)})",
        help=(
            "按代码所属市场筛选「自选观察」与自选阈值提醒 (与「所属列表」"
            "自由分组无关); 持仓明细、KPI 与净值走势始终统计全部持仓 "
            "(行情也只拉持仓 + 所选市场, 加快首屏)。全屏编辑或有未保存的"
            "全屏修改时锁定范围, 避免修改跨范围错位。"
        ),
        disabled=watch_locked,
        **STATIC_SELECT_KW,
    )
    # 「刷新选中」按钮在表格下方, 回调只把代码暂存; 这里取一次即清, 本次
    # 渲染只回源这几只 (不重拉整个范围), 下轮 rerun 不会重复刷新。
    refresh_symbols = tuple(
        st.session_state.pop("_refresh_quotes_pending", ()) or ()
    )
    watch_entries = entries_for_market(watch, None if scope == "全部" else scope)
    if scope != "全部":
        st.caption(
            ":material/filter_alt: 当前仅筛选自选观察 (持仓/净值仍统计全部持仓)"
        )
    fetch_symbols = tuple(
        dict.fromkeys(holding_symbols + [str(e["symbol"]) for e in watch_entries])
    )
    if scope == "全部" and len(fetch_symbols) > 100:
        st.caption(
            f":material/info: 全部范围共 {len(fetch_symbols)} 个代码; "
            "无缓存冷启动拉取需要一些时间, 选具体列表可显著加快 "
            "(行情 5 分钟内有效, 30 分钟内的旧数据先展示后后台刷新)。"
        )

    # 首屏刷新计划每次渲染重建 (行情/汇率各自判定陈旧), 看门狗片段据此刻度调度
    _plan_reset()
    quotes, errors, notes = _load_quotes(
        fetch_symbols,
        prefer_akshare,
        use_ibkr,
        use_longport,
        crypto_source,
        refresh_symbols=refresh_symbols,
    )
    if not quotes:
        st.error(
            "未能获取任何行情。请检查网络: Yahoo 需可访问 finance.yahoo.com; "
            "国内网络可勾选 akshare 优先。"
        )
        with st.expander("错误详情"):
            for k, v in errors.items():
                st.write(f"{k}: {v}")
        # 冷启动失败时 _load_quotes 已把 plan 标脏并让看门狗按最短间隔补刷;
        # 但下面的 st.stop() 会终止本页渲染, 若看门狗在 stop 之后才注册,
        # 自动重试永远不会启动, 用户只能手动刷新。
        _first_screen_watchdog()
        st.stop()

    issues: list[str] = []
    if not holdings.empty:
        holding_currencies = set()
        for s in holding_symbols:
            try:
                key = parse(s).yahoo
            except ValueError:
                key = s
            if key in quotes:
                holding_currencies.add(quotes[key].currency)
        currencies = tuple(sorted(holding_currencies))
        fx, fx_missing = _load_fx(base, currencies, use_ibkr_fx)
        view, view_issues = build_view(holdings.to_dict("records"), quotes, fx)
        issues += view_issues + [f"汇率缺失: {c}" for c in fx_missing]
        summary = summarize(view)
        m = summary
    else:
        view = pd.DataFrame()
        # 无持仓 → 无汇率需求: 清空槽位与年龄, 别让上一渲染的币种参数继续参与保温
        plan = _plan()
        plan["fx"] = None
        plan["f_age"] = 0.0

    # 看门狗片段: 后台刷新完成即 rerun 换新; 无刷新任务时零开销。放在行情/汇率
    # 都判定完之后 —— 一个后台任务同时刷两者, 避免分两轮刷新
    _first_screen_watchdog()

    # 每次成功渲染都 upsert 当天快照 (主键 日期+币种, 同日覆盖): 比只在
    # 「当天首次」写一次更稳 —— 冷启动行情不全时先写的偏低值, 会在后台
    # 刷新完成后的 rerun 被修正。写失败只记日志, 不能拖垮组合页。
    # 只有编辑器内容与已落盘持仓一致时才写历史净值。用户在侧栏改了数量但
    # 没点「保存」时, 页面仍用编辑值预览, 但持久化净值不能跟着未确认的输入
    # 走 (否则 portfolio.json 还是旧持仓, nav_history.db 却记了新市值)。
    if not view.empty and _holdings_unchanged(
        holdings.to_dict("records"), portfolio.get("holdings", [])
    ):
        row = nav.record_from_summary(
            datetime.now().date().isoformat(), base, summary, view
        )
        # 值与上次写入完全一致时跳过: 页面交互/看门狗 rerun 很频繁, 同一行
        # 反复 upsert 只是无谓的磁盘写。后台刷新修正了数值 (或换了日期/币种/
        # 持仓明细) 时指纹变化, 照常覆盖。
        if row != st.session_state.get(_NAV_SNAPSHOT_KEY):
            try:
                nav.save_rows([row])
            except Exception as e:  # noqa: BLE001 - 历史净值是附加能力
                logging.getLogger(__name__).warning("历史净值保存失败: %s", e)
            else:
                st.session_state[_NAV_SNAPSHOT_KEY] = row

    # 页面勾选「显示 TTM 股息率」后, 本轮构建就给整张自选表补列; 勾选控件在
    # 自选 tab 内, 改值时 Streamlit 会 rerun, 这里读取的已是新值。
    show_yield = bool(st.session_state.get("watch_show_yield", False))
    wview, wissues = build_watchlist_view(
        watch_entries, quotes, include_yield=show_yield
    )
    issues += wissues
    trig_all = triggered_entries(wview)

    # ---- 数据来源 / 取数提示 ----
    if notes:
        for n in notes:
            st.caption(f":material/info: {n}")
    src_counts: dict[str, int] = {}
    for q in quotes.values():
        src = display_source(getattr(q, "source", None))
        if src:
            src_counts[src] = src_counts.get(src, 0) + 1
    if src_counts:
        st.caption(
            "数据来源: "
            + " · ".join(f"{k} ×{v}" for k, v in sorted(src_counts.items()))
            + " (明细见持仓/自选表「数据来源」列)",
            help=(
                "美股/港股/全球 Yahoo Finance; A股/北交所 akshare 优先 (港股 akshare 兜底); "
                "加密货币 Binance; 汇率 CFETS + yfinance。可选前置源: 长桥 / IBKR (设置页开启)。"
                "每个代码实际命中的源见持仓/自选表「数据来源」列。"
                "非美股行情一般延迟 15-30 分钟, 仅供个人参考。"
            ),
        )

    # ---- KPI 卡片 (券商 App 风格: 关键数字前置) ----
    if not view.empty:
        cov = m.get("cost_coverage")
        pnl_delta = (
            f"{m['total_pnl_pct']:+.2%} (覆盖 {cov:.0%})"
            if m["total_pnl_pct"] is not None and cov is not None and cov < 1.0
            else f"{m['total_pnl_pct']:+.2%}"
            if m["total_pnl_pct"] is not None
            else None
        )
        with st.container(horizontal=True, key="fp_kpi"):
            st.metric(f"总市值 ({base})", fmt(m["total_value"]), border=True)
            st.metric(
                f"浮动盈亏 ({base})",
                fmt(m["total_pnl"]),
                pnl_delta,
                delta_color=S.delta_color(),  # 涨跌配色跟随设置: 红↑绿↓ 或 绿↑红↓
                border=True,
            )
            st.metric(
                f"今日估算 ({base})",
                fmt(m["today_pnl"]),
                None if m["today_pnl"] is None else f"{m['today_pnl']:+,.0f}",
                delta_color=S.delta_color(),
                border=True,
            )
            st.metric(
                "持仓 / 自选" + ("" if scope == "全部" else f" · {scope}"),
                # view/wview 只含有行情的行, 缺行情持仓会从计数里消失;
                # 计数应与明细表一致, 用原始条目数。
                f"{len(holdings)} / {len(watch_entries)}",
                border=True,
            )

    # ---- 净值走势 (历史快照; 无历史时给保存/回填提示) ----
    _render_nav_section(base)

    # ---- 阈值告警前置 (最关键信息, 类似券商推送条) ----
    if not trig_all.empty:
        with st.container(border=True):
            top, more = st.columns([5, 1], vertical_alignment="center")
            scope_tag = "" if scope == "全部" else f" ({scope})"
            # 主行只放计数摘要; 几十个代码全部铺开会占好几页, 明细收进弹层
            top.markdown(
                f":material/notifications_active: "
                f"**{len(trig_all)} 只自选触及价格阈值**{scope_tag} · "
                + _trigger_summary(trig_all)
            )
            with more.popover("详情", icon=":material/expand_more:", width="stretch"):
                _render_trigger_table(trig_all)

    if errors or issues:
        # errors (取数失败) 与 issues (视图计算问题) 可能报同一代码的同一原因
        # (如无法解析的代码在 _local_quote_errors 与 build_view 各产生一条):
        # 按完整文本去重, 否则展开明细里出现两遍、标题计数也翻倍。
        detail = _merged_issue_lines(errors, issues)
        with st.expander(
            f":material/warning: 数据问题 ({len(detail)})",
            icon=":material/warning:",
        ):
            st.caption(
                "失败代码会进入 5 分钟负缓存 (避免反复撞击限流的数据源); "
                "想立刻重试, 在下方明细/自选表选中代码后点「刷新选中」, 只重取这几只。"
            )
            for line in detail:
                st.write(f"- {line}")

    watch_tab = f":material/visibility: 自选观察 · {scope} ({len(watch_entries)})"
    if len(trig_all):
        watch_tab += f" :red[🔔{len(trig_all)}]"
    tab1, tab4, tab2 = st.tabs(
        [
            ":material/table_chart: 持仓明细",
            watch_tab,
            ":material/donut_large: 资产配置",
        ]
    )
    with tab1:
        detail = _detail_with_unpriced(
            view, holdings.to_dict("records") if not holdings.empty else []
        )
        if detail.empty:
            st.info("暂无持仓数据。")
        else:
            if "source" in detail.columns:
                detail["source"] = detail["source"].map(display_source)
            styled = detail.style.map(
                _pnl_color, subset=["change_pct", "pnl", "pnl_pct", "today_pnl"]
            )
            detail_event = st.dataframe(
                styled,
                width="stretch",
                height=min(120 + 35 * len(detail), 560),
                hide_index=True,
                on_select="rerun",
                selection_mode="multi-row",
                key="holdings_detail_select",
                column_config={
                    "symbol": st.column_config.TextColumn(
                        "代码", pinned=True, width="small"
                    ),
                    "name": st.column_config.TextColumn("名称", width="medium"),
                    "market": st.column_config.TextColumn("市场", width="small"),
                    "currency": st.column_config.TextColumn("币种", width="small"),
                    "source": st.column_config.TextColumn(
                        "数据来源",
                        width="small",
                        help="本次行情实际命中的数据源 (长桥/IBKR 优先时标注; 缓存沿用上次来源)",
                    ),
                    "price": st.column_config.NumberColumn(
                        "现价", format="%.3f", width="small"
                    ),
                    "change_pct": st.column_config.NumberColumn(
                        "涨跌%", format="%+.2f%%", width="small"
                    ),
                    "quantity": st.column_config.NumberColumn(
                        "数量", format="%,.6f", width="small"
                    ),
                    "avg_cost": st.column_config.NumberColumn(
                        "成本(当地)", format="%.4f", width="small"
                    ),
                    "market_value": st.column_config.NumberColumn(
                        f"市值({base})", format="%,.0f", width="small"
                    ),
                    "cost": st.column_config.NumberColumn(
                        f"成本({base})", format="%,.0f", width="small"
                    ),
                    "pnl": st.column_config.NumberColumn(
                        f"盈亏({base})", format="%+,.0f", width="small"
                    ),
                    "pnl_pct": st.column_config.NumberColumn(
                        # pnl_pct 是小数比值 (0.5 = +50%), percent 预定义格式
                        # 走 Intl percent 自动乘 100; 直套 "%+.2f%%" 会小 100 倍
                        "盈亏%", format="percent", width="small"
                    ),
                    "weight": None,
                    "weight_pct": st.column_config.ProgressColumn(
                        "权重",
                        min_value=0,
                        max_value=100,
                        format="%.1f%%",
                        width="small",
                    ),
                    "today_pnl": st.column_config.NumberColumn(
                        f"今日({base})", format="%+,.0f", width="small"
                    ),
                },
            )
            selected = _selected_symbols(detail_event, detail)
            st.session_state["_selected_holdings"] = selected
            dl_l, dl_mid, dl_rf, dl_r = st.columns([1, 1, 1, 2])
            dl_l.download_button(
                "导出 CSV",
                # 与页面明细表同口径: 包含缺行情/无法估值但仍存在的持仓,
                # 否则导出会静默少行, 用户以为持仓丢了。
                detail.to_csv(index=False).encode("utf-8-sig"),
                file_name=f"portfolio_{datetime.now():%Y%m%d}.csv",
                mime="text/csv",
                icon=":material/download:",
                width="stretch",
            )
            dl_mid.button(
                f"刷新选中{f' ({len(selected)})' if selected else ''}",
                icon=":material/refresh:",
                width="stretch",
                key="refresh_holdings_selected",
                disabled=not selected,
                on_click=_stage_refresh_holdings,
                help="只强制重取选中代码 (跳过缓存与 5 分钟负缓存), 其它代码不重新请求",
            )
            dl_rf.button(
                f"删除选中{f' ({len(selected)})' if selected else ''}",
                icon=":material/delete:",
                width="stretch",
                key="delete_holdings_selected",
                disabled=not selected,
                on_click=_stage_delete_holdings,
            )
            if selected:
                dl_r.caption("已选: " + "、".join(selected))
            else:
                dl_r.caption("点击表格行可多选，再点「刷新选中」或「删除选中」。")

    with tab2:
        if view.empty:
            st.info("暂无持仓数据。")
        else:
            c1, c2, c3 = st.columns(3)
            with c1:
                st.plotly_chart(
                    theme.style_chart(
                        px.pie(
                            view,
                            names="market",
                            values="market_value",
                            title="按市场",
                            color_discrete_sequence=theme.CHART_COLORS,
                        )
                    ),
                    width="stretch",
                )
            with c2:
                st.plotly_chart(
                    theme.style_chart(
                        px.pie(
                            view,
                            names="currency",
                            values="market_value",
                            title="按币种",
                            color_discrete_sequence=theme.CHART_COLORS,
                        )
                    ),
                    width="stretch",
                )
            with c3:
                st.plotly_chart(_symbol_pie(view), width="stretch")
            st.plotly_chart(
                theme.style_chart(
                    px.bar(
                        view.head(15),
                        x="symbol",
                        y="market_value",
                        color="market",
                        title=f"持仓市值 Top 15 ({base})",
                        color_discrete_sequence=theme.CHART_COLORS,
                    )
                ),
                width="stretch",
            )

    with tab4:
        if not watch.get("watchlist"):
            st.info("自选为空。在左侧「自选提醒」中添加代码与价格阈值。")
        else:
            # 「市场分组」已前置到取数处 (key=watch_scope, 行情按市场拉取),
            # 视图 wview 与触发项 trig_all 均按同一范围构建, 此处只留排序
            # 与 TTM 股息率展示开关 (开关改值会 rerun, 顶部的 build 读取新值)。
            with st.container(
                key="watchlist_panel_fs" if watch_fs else "watchlist_panel"
            ):
                yield_col, sort_col, fs_col = st.columns(
                    [3, 2, 1], vertical_alignment="bottom"
                )
                yield_col.checkbox(
                    "显示 TTM 股息率",
                    key="watch_show_yield",
                    disabled=watch_locked,
                    help=(
                        "勾选后为当前市场分组补 TTM 股息率列 "
                        "(源顺序沿用「实时行情」链, 6h 缓存); "
                        "首次冷启动会给每只股票发一次基本面请求。"
                    ),
                )
                sort_mode = sort_col.selectbox(
                    "排序",
                    ["默认 (触发优先)", "阈值等级", "当日涨跌幅 ↓", "当日涨跌幅 ↑"],
                    key="watch_sort",
                    label_visibility="collapsed",
                    width=200,
                    disabled=watch_locked,
                    **STATIC_SELECT_KW,
                )
                if fs_col.button(
                    "退出全屏" if watch_fs else "全屏",
                    icon=(
                        ":material/fullscreen_exit:"
                        if watch_fs
                        else ":material/fullscreen:"
                    ),
                    key="watchlist_fullscreen_toggle",
                    width="stretch",
                    help=(
                        "全屏查看并编辑自选表; 退出全屏后表格只读, "
                        "但全屏里未保存的修改仍可点「保存」落盘"
                    ),
                ):
                    old_epoch = int(st.session_state.get("watchlist_edit_epoch", 0))
                    st.session_state.pop(
                        f"watchlist_main_editor_{old_epoch}", None
                    )
                    st.session_state["watchlist_edit_epoch"] = old_epoch + 1
                    st.session_state["watchlist_fullscreen"] = not watch_fs
                    st.rerun()
                trig = trig_all
                # 批量行情失败时 wissues 可能上百条: 逐条 caption 会把自选表挤到
                # 首屏之外。这里只留一行原因计数, 完整明细在上方「数据问题」里。
                render_issue_summary(
                    wissues,
                    noun="自选数据问题",
                    hint="详情见上方「数据问题」",
                    details=False,
                )
                if not trig.empty:
                    # 触发项可能有几十上百条: 逐条 st.warning 会把自选表挤到几页
                    # 之外。这里折叠成一条摘要 + 定高滚动小表, 默认只占一行。
                    with st.expander(
                        f"已触发 {len(trig)} 只 · {_trigger_summary(trig)}",
                        icon=":material/notifications_active:",
                        # 少量触发直接展开; 几十条时默认收起, 避免刷屏
                        expanded=len(trig) <= 5,
                    ):
                        _render_trigger_table(trig)
                else:
                    st.caption(":material/check_circle: 自选中暂无阈值触发")
                st.caption(
                    f"市场分组: {scope} ({len(watch_entries)} 只) · "
                    "只影响自选观察/阈值提醒, 持仓与净值统计全部持仓 · "
                    "阈值按当地货币, I 预警 / II 强提醒。"
                )
                if not wview.empty:
                    mode_map = {
                        "默认 (触发优先)": "default",
                        "阈值等级": "severity",
                        "当日涨跌幅 ↓": "change_desc",
                        "当日涨跌幅 ↑": "change_asc",
                    }
                    wview = sort_watchlist(wview, mode_map.get(sort_mode, "default"))
                if wview.empty:
                    st.info("自选行情全部缺失 (行情源失败或代码无效), 详情见上方数据问题。")
                else:
                    if "source" in wview.columns:
                        wview["source"] = wview["source"].map(display_source)
                    watch_col_cfg = {
                        "symbol": st.column_config.TextColumn("代码", width="small"),
                        "name": st.column_config.TextColumn("名称", width="medium"),
                        "market": st.column_config.TextColumn("市场", width="small"),
                        "price": st.column_config.NumberColumn(
                            "现价", format="%.3f", width="small"
                        ),
                        "metric": st.column_config.TextColumn("基准", width="small"),
                        "source": st.column_config.TextColumn(
                            "数据来源",
                            width="small",
                            help="本次行情实际命中的数据源 (长桥/IBKR 优先时标注; 缓存沿用上次来源)",
                        ),
                        "currency": st.column_config.TextColumn("币种", width="small"),
                        "book_value": st.column_config.NumberColumn(
                            "每股净资产", format="%.2f", width="small"
                        ),
                        "market_cap": st.column_config.NumberColumn(
                            "总市值", format="%.0f", width="small"
                        ),
                        "base_value": st.column_config.NumberColumn(
                            "基准值", format="%.2f", width="small"
                        ),
                        "dividend_yield_ttm_pct": st.column_config.NumberColumn(
                            "股息率 TTM",
                            format="%.2f%%",
                            width="small",
                            help="最近 12 个月已派息 ÷ 现价 (Yahoo/EODHD, 6h 缓存)",
                        ),
                        "upper_1": st.column_config.NumberColumn(
                            "上限 I", format="%.2f", width="small"
                        ),
                        "upper_2": st.column_config.NumberColumn(
                            "上限 II", format="%.2f", width="small"
                        ),
                        "lower_1": st.column_config.NumberColumn(
                            "下限 I", format="%.2f", width="small"
                        ),
                        "lower_2": st.column_config.NumberColumn(
                            "下限 II", format="%.2f", width="small"
                        ),
                        "status": st.column_config.TextColumn("状态", width="small"),
                        "change_pct": st.column_config.NumberColumn(
                            "涨跌%", format="%+.2f%%", width="small"
                        ),
                        "dist_upper_1_pct": st.column_config.NumberColumn(
                            "距上限 I %", format="%.1f", width="small"
                        ),
                        "dist_upper_2_pct": st.column_config.NumberColumn(
                            "距上限 II %", format="%.1f", width="small"
                        ),
                        "dist_lower_1_pct": st.column_config.NumberColumn(
                            "距下限 I %", format="%.1f", width="small"
                        ),
                        "dist_lower_2_pct": st.column_config.NumberColumn(
                            "距下限 II %", format="%.1f", width="small"
                        ),
                        "note": st.column_config.TextColumn("备注", width="medium"),
                        "triggered": None,
                    }
                    if watch_fs or watch_pending_edit:
                        has_unsaved = False
                        by_sym = {
                            _norm_sym(str(e.get("symbol") or "")): e
                            for e in watch_entries
                        }
                        ordered_entries = [
                            by_sym.get(_norm_sym(str(sym)), {})
                            for sym in wview["symbol"].tolist()
                        ]
                        disk_df = _build_main_watchlist_editor_df(
                            wview, ordered_entries
                        )
                        pending_dict = (
                            watch_pending if isinstance(watch_pending, dict) else {}
                        )
                        editor_col_cfg = {
                            **watch_col_cfg,
                            "name": st.column_config.TextColumn(
                                "名称",
                                width="medium",
                                help="留空则沿用行情返回的名称",
                            ),
                            "lists": st.column_config.TextColumn(
                                "所属列表 (逗号分隔)", width="medium"
                            ),
                            "metric": st.column_config.SelectboxColumn(
                                "指标基准",
                                options=list(_WATCH_METRIC_OPTIONS),
                                width="small",
                                help=(
                                    "price=现价 (默认); pb=市净率; "
                                    "mcap=总市值; dividend_yield=TTM 股息率"
                                ),
                            ),
                            "note": st.column_config.TextColumn(
                                "备注", width="medium"
                            ),
                        }
                        if watch_fs:
                            shown_df = _apply_pending_watchlist_edits(
                                disk_df, pending_dict
                            )
                            edited_w = st.data_editor(
                                shown_df,
                                key=watch_editor_key,
                                hide_index=True,
                                width="stretch",
                                disabled=[
                                    c
                                    for c in shown_df.columns
                                    if c not in _WATCH_MAIN_EDITABLE
                                ],
                                column_config=editor_col_cfg,
                            )
                            # 显式把 data_editor 的 edited_rows 叠到返回值上, 再
                            # 与磁盘基线比出待保存改动存进 session: 退出全屏后
                            # 不再依赖 data_editor 自身状态 (非全屏不渲染它)。
                            current_df = _apply_editor_state_to_df(
                                edited_w,
                                st.session_state.get(watch_editor_key),
                            )
                            pending_now = _diff_main_watchlist_edits(
                                disk_df, current_df
                            )
                            has_unsaved = bool(pending_now)
                            if pending_now:
                                st.session_state[_WATCH_PENDING_EDITS_KEY] = pending_now
                            else:
                                st.session_state.pop(_WATCH_PENDING_EDITS_KEY, None)
                        else:
                            current_df = _apply_pending_watchlist_edits(
                                disk_df, pending_dict
                            )
                            has_unsaved = bool(pending_dict)
                            st.dataframe(
                                current_df,
                                hide_index=True,
                                width="stretch",
                                column_config={
                                    **watch_col_cfg,
                                    "name": st.column_config.TextColumn(
                                        "名称", width="medium"
                                    ),
                                    "lists": st.column_config.TextColumn(
                                        "所属列表 (逗号分隔)", width="medium"
                                    ),
                                    "metric": st.column_config.TextColumn(
                                        "指标基准", width="small"
                                    ),
                                    "note": st.column_config.TextColumn(
                                        "备注", width="medium"
                                    ),
                                },
                            )
                        wc_save, wc_cancel, wc_hint = st.columns([1, 1, 3])
                        if wc_save.button(
                            "保存",
                            # 有未保存修改才用主色高亮; 无修改退回次要按钮色,
                            # 一眼区分「可保存的改动」与「空保存」两种状态。
                            type="primary" if has_unsaved else "secondary",
                            icon=":material/save:",
                            width="stretch",
                            key="save_watchlist_main_edit",
                            help=(
                                "保存当前修改"
                                if has_unsaved
                                else "没有未保存的修改"
                            ),
                        ):
                            try:
                                new_entries = _apply_main_watchlist_edits(
                                    current_df,
                                    ordered_entries,
                                    merge_entries(watch),
                                )
                                with storage.edit_watchlist(WATCHLIST_PATH) as wl:
                                    wl["watchlist"] = new_entries
                            except (DataFileLocked, CorruptDataError, OSError) as e:
                                st.error(f"自选保存失败: {e}")
                            else:
                                _clear_quote_caches(fx=False)
                                st.session_state.pop(_WATCH_PENDING_EDITS_KEY, None)
                                st.session_state.pop(watch_editor_key, None)
                                st.session_state["watchlist_edit_epoch"] = (
                                    watch_edit_epoch + 1
                                )
                                st.toast("自选已保存")
                                st.rerun()
                        if wc_cancel.button(
                            "放弃修改",
                            icon=":material/undo:",
                            width="stretch",
                            key="cancel_watchlist_main_edit",
                        ):
                            st.session_state.pop(_WATCH_PENDING_EDITS_KEY, None)
                            st.session_state.pop(watch_editor_key, None)
                            st.session_state["watchlist_edit_epoch"] = (
                                watch_edit_epoch + 1
                            )
                            st.rerun()
                        wc_hint.caption(
                            (
                                "全屏编辑: 直接改阈值/基准/所属列表/名称/备注; "
                                "代码列只读, 新增/删除代码走侧边栏或退出全屏。"
                            )
                            if watch_fs
                            else (
                                "非全屏模式不可继续编辑; 可点「保存」保存刚才"
                                "全屏模式下的修改, 或点「全屏」继续编辑。"
                            )
                        )
                    else:
                        styled_w = wview.style.map(
                            _pnl_color, subset=["change_pct"]
                        ).map(
                            lambda v: (
                                f"color: {S.up_down_colors()[0]}; font-weight: 600"
                                if str(v).startswith(("🟠", "🔴"))
                                else (
                                    "color: #f0a30a; font-weight: 600"
                                    if str(v).startswith("🟡")
                                    else (
                                        f"color: {S.up_down_colors()[1]}; font-weight: 600"
                                        if str(v).startswith("🟢")
                                        else ""
                                    )
                                )
                            ),
                            subset=["status"],
                        )
                        w_event = st.dataframe(
                            styled_w,
                            on_select="rerun",
                            selection_mode="multi-row",
                            key="watchlist_detail_select",
                            column_config=watch_col_cfg,
                        )
                        w_selected = _selected_symbols(w_event, wview)
                        st.session_state["_selected_watchlist"] = w_selected
                        wc1, wc_rf, wc2 = st.columns([1, 1, 3])
                        wc1.button(
                            f"删除选中{f' ({len(w_selected)})' if w_selected else ''}",
                            icon=":material/delete:",
                            width="stretch",
                            key="delete_watchlist_selected",
                            disabled=not w_selected,
                            on_click=_stage_delete_watchlist,
                        )
                        wc_rf.button(
                            f"刷新选中{f' ({len(w_selected)})' if w_selected else ''}",
                            icon=":material/refresh:",
                            width="stretch",
                            key="refresh_watchlist_selected",
                            disabled=not w_selected,
                            on_click=_stage_refresh_watchlist,
                            help="只强制重取选中代码 (跳过缓存与 5 分钟负缓存), 其它代码不重新请求",
                        )
                        if w_selected:
                            wc2.caption("已选: " + "、".join(w_selected))
                        else:
                            wc2.caption(
                                "点击表格行可多选，再点「刷新选中」或「删除选中」。"
                            )
