"""「基本面分析」页面: 股票估值指标 (PE / PB / 股息率) + A+H 股票 AH 溢价.

- 估值指标: 任意股票的最新 PE(TTM)/PB/股息率快照, A股/港股/美股最近财报
  的官方原文链接, 以及历史 PE/PB 曲线 (百度股市通)。数据口径见
  tracker.valuation / tracker.filings。
- AH 溢价: 查询到 A+H 股票时, 在估值数据下方自动附加单只股票的溢价率:
  A 股收盘 ÷ (H 股收盘 × HKD→CNY 汇率) − 1, 以 A 股交易日为时间轴,
  H 股/汇率取当日或之前最近收盘。曲线用与 K线页相同的 lightweight-charts
  组件, 0% 处画同价参考线。非 A/H 股票不显示该区块。
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd
import streamlit as st

from . import settings, theme
from .search_widget import render_symbol_search
from .widgets import STATIC_SELECT_KW

from tracker import ah_premium, charting, filings, valuation
from tracker.util import format_pct as _fmt_pct
from tracker.util import format_price as _fmt_price
from tracker.util import format_ratio as _fmt_ratio

# 与 K线页共用组件实现, 但用独立注册名: 同一 Streamlit 进程内不同组件实例
# 各自持有 DOM/视口状态, 避免与 K线页的图表互相影响。
_LINE_CHART = st.components.v2.component(
    "lwc_fundamentals_line",
    html=charting.KLINE_COMPONENT_HTML,
    css=charting.KLINE_COMPONENT_CSS,
    js=charting.kline_component_js(),
)

_MONTHS = [3, 6, 12, 24, 36, 60]


@st.cache_data(ttl=3600, max_entries=1, show_spinner=False)
def cached_ah_pairs():
    """A+H 股票对目录 (磁盘无关的进程内缓存; 目录失败由模块内置兜底)."""
    return ah_premium.list_pairs()


@st.cache_data(ttl=1800, max_entries=64, show_spinner=False)
def cached_ah_premium(
    a_symbol: str,
    h_symbol: str,
    months: int,
    refresh: bool = False,
):
    """AH 溢价曲线 (st.cache_data 层; 底层 K线/汇率本身还有磁盘缓存)."""
    return ah_premium.fetch_ah_premium(
        a_symbol,
        h_symbol,
        months=months,
        refresh=refresh,
    )


@st.cache_data(ttl=21600, max_entries=256, show_spinner=False)
def cached_valuation(symbol: str, refresh: bool = False):
    """最新估值快照 (PE/PB/股息率; 底层模块另有 6h 进程内缓存)."""
    snap = valuation.fetch_snapshot(symbol, refresh=refresh)
    # yfinance 失败回落到东财时快照没有 TTM 股息率, 按配置源链继续兜底
    return valuation.fill_ttm_yield(symbol, snap, refresh=refresh)


@st.cache_data(ttl=21600, max_entries=256, show_spinner=False)
def cached_filings(symbol: str, refresh: bool = False):
    """最近财报原文链接 (底层模块另有 6h 进程内缓存)."""
    return filings.fetch_filings(symbol, refresh=refresh)


@st.cache_data(ttl=21600, max_entries=64, show_spinner=False)
def cached_valuation_history(
    symbol: str,
    metric: str,
    months: int,
    refresh: bool = False,
):
    """历史 PE/PB 曲线 (底层 series_cache 6h + 百度接口)."""
    return valuation.fetch_history(
        symbol,
        metric=metric,
        months=months,
        refresh=refresh,
    )


def clear_ah_caches() -> None:
    """强制刷新 AH 溢价: 清页面缓存, 并让底层取数穿透磁盘/汇率缓存."""
    cached_ah_pairs.clear()
    cached_ah_premium.clear()
    # list_pairs() 在 st.cache_data 之外还有 1h 的模块级缓存; 不清掉的话
    # 上面的 cached_ah_pairs.clear() 只会重新命中旧目录, 强制刷新失效。
    ah_premium.clear_pair_cache()


def clear_valuation_caches() -> None:
    """强制刷新估值数据: 清快照/历史/财报与 AH 溢价的进程内缓存."""
    cached_valuation.clear()
    cached_valuation_history.clear()
    cached_filings.clear()
    cached_ah_premium.clear()
    valuation.clear_cache()
    filings.clear_cache()


def _fmt_snapshot_time(ts: float) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")


def _normalize_valuation_input(raw: str) -> str:
    """宽松代码输入 → Yahoo 规范代码 (实现与 CLI 共用 valuation)."""
    return valuation.normalize_stock_input(raw)


def render_fundamentals_page() -> None:
    """「基本面分析」页入口: 估值指标; A+H 股票下方自动附加 AH 溢价."""
    theme.page_header("基本面分析", eyebrow="FUNDAMENTALS")
    st.caption(
        "输入代码或名称搜索股票: PE(TTM)、PB、股息率、历史分位与最近财报; "
        "查询到 A+H 股票时会自动在下方显示 AH 溢价。"
    )
    _render_valuation()


# ---------- 估值指标子视图 ----------


def _render_valuation_metrics(snap: valuation.ValuationSnapshot) -> None:
    """最新估值卡片 + 口径说明."""
    with st.container(horizontal=True):
        st.metric(
            "PE (TTM)",
            _fmt_ratio(snap.pe_ttm),
            help="滚动市盈率 = 股价 ÷ 最近 12 个月每股收益; 亏损时无意义显示 —",
        )
        if snap.pe_dynamic is not None:
            st.metric(
                "PE (动态)",
                _fmt_ratio(snap.pe_dynamic),
                help="东财实时口径 (市盈率动), A 股/港股可用; 与 PE(TTM) 不可直接比较",
            )
        st.metric(
            "PB",
            _fmt_ratio(snap.pb),
            help="市净率 = 股价 ÷ 每股净资产; 负净资产时无意义显示 —",
        )
        st.metric(
            "股息率 (TTM)",
            _fmt_pct(snap.dividend_yield_ttm_pct),
            help="最近 12 个月已派息 ÷ 股价 (Yahoo trailingAnnualDividendYield)",
        )
        st.metric(
            "股息率 (前瞻)",
            _fmt_pct(snap.dividend_yield_pct),
            help="数据源给出的前瞻年化股息率; 与 TTM 口径不同, 不作为滚动收益率",
        )
        st.metric(
            "5 年平均股息率",
            _fmt_pct(snap.dividend_yield_5y_avg_pct),
            help="数据源提供的近 5 年平均股息率, 用于判断当前股息率高低",
        )

    bits = [f"{snap.market_label} · {snap.currency}"]
    if snap.forward_pe is not None:
        bits.append(f"Forward PE {_fmt_ratio(snap.forward_pe)}")
    if snap.eps_ttm is not None:
        bits.append(f"EPS(TTM) {_fmt_price(snap.eps_ttm)}")
    if snap.book_value is not None:
        bits.append(f"BVPS {_fmt_price(snap.book_value)}")
    if snap.payout_ratio_pct is not None:
        bits.append(f"派息率 {_fmt_pct(snap.payout_ratio_pct)}")
    st.caption(" · ".join(bits))
    source_label = {
        "yfinance": "Yahoo Finance",
        "eodhd": "EODHD",
        "akshare_em": "akshare / 东财",
        "akshare_sina": "akshare / 新浪",
        # 旧磁盘快照 (6h TTL) 里的 source 仍是旧 id
        "akshare": "akshare / 东财",
        "sina": "akshare / 新浪",
    }.get(snap.source, snap.source or "未知")
    st.caption(
        f"快照时间 {_fmt_snapshot_time(snap.fetched_at)} · 数据源 {source_label}。"
        "PE/PB 为负 (亏损/负净资产) 时按「无意义」显示 —。"
        + (
            " PE (动态) 是东财实时口径, 与 PE(TTM) 不可直接比较。"
            if snap.pe_dynamic is not None
            else ""
        )
    )


def _render_valuation_history(symbol: str, months: int, force: bool) -> None:
    """历史 PE/PB 曲线 + 区间摘要 + 明细."""
    labels = {v: k for k, v in valuation.METRIC_LABELS.items()}
    label = st.segmented_control(
        "历史估值指标",
        list(labels),
        default=valuation.METRIC_LABELS[valuation.METRIC_PE],
        key="valuation_metric",
    )
    metric = labels.get(label or "", valuation.METRIC_PE)
    metric_label = valuation.METRIC_LABELS[metric]

    if not valuation.history_supported(symbol):
        st.info(
            "历史 PE/PB 曲线目前支持 A 股 / 港股 / 美股; "
            "当前快照仍可用于 yfinance 覆盖的其它股票。"
        )
        return

    try:
        with st.spinner(f"拉取 {symbol} 近 {months} 个月 {metric_label}..."):
            hist = cached_valuation_history(
                symbol,
                metric,
                months,
                refresh=force,
            )
    except Exception as e:  # noqa: BLE001 - 历史曲线失败只提示, 不影响快照
        st.warning(f"{symbol}: {metric_label} 历史取数失败 ({e})")
        return

    if not isinstance(hist, pd.DataFrame) or hist.empty:
        st.warning(f"{symbol}: 无有效 {metric_label} 历史数据。")
        return

    payload = charting.line_payload(
        hist,
        value_col="value",
        title=f"{symbol} · {metric_label} · 近 {months} 个月",
        series_name=metric_label,
        precision=2,
        unit="x",
        green_up=settings.green_up(),
        height=520,
        init_bars=max(1, len(hist)),
        query_id=f"{symbol}|{metric}|{months}",
    )
    _LINE_CHART(key="valuation_chart", data=payload, height=520)

    summary = valuation.summarize_history(hist)
    with st.container(horizontal=True):
        st.metric("最新", _fmt_ratio(summary["latest"]))
        st.metric("区间均值", _fmt_ratio(summary["mean"]))
        st.metric(
            f"区间最高 ({summary['high_date']})",
            _fmt_ratio(summary["high"]),
        )
        st.metric(
            f"区间最低 ({summary['low_date']})",
            _fmt_ratio(summary["low"]),
        )

    st.caption(
        f"区间 {summary['first_date']} ~ {summary['last_date']} "
        f"({summary['bars']} 个交易日)，当前 {metric_label} 处于区间 "
        f"{summary['percentile']:.0f}% 分位。"
        "历史曲线来自百度股市通；分位越低表示相对自身历史越便宜。"
    )

    with st.expander("查看历史明细 (最近 60 个交易日)"):
        detail = hist.tail(60).copy()
        detail["date"] = pd.to_datetime(detail["date"]).dt.strftime("%Y-%m-%d")
        detail = detail.rename(columns={"date": "日期", "value": metric_label})
        st.dataframe(detail, width="stretch", hide_index=True)


def _md_link_text(text: str) -> str:
    """Markdown 链接文字转义 (报告标题可能含方括号)."""
    return str(text).replace("[", r"\[").replace("]", r"\]")


def _render_filings(symbol: str, force: bool) -> None:
    """最近财报原文链接 (A股 巨潮 / 港股 HKEX / 美股 SEC)."""
    st.markdown("##### 最新财报")
    if not filings.filings_supported(symbol):
        reason = filings.unavailable_reason(symbol)
        if reason:
            st.caption(
                "最新财报链接目前覆盖 A股/北交所、港股、美股、澳股、"
                "英股、日股、韩股；"
                f"当前市场暂未接入（{reason}）。"
            )
        else:
            st.caption(
                "最新财报链接目前覆盖 A股/北交所、港股、美股、澳股、"
                "英股、日股、韩股。"
            )
        return

    try:
        with st.spinner(f"拉取 {symbol} 最近财报链接..."):
            items = cached_filings(symbol, refresh=force)
    except Exception as e:  # noqa: BLE001 - 财报链接失败不影响估值快照/曲线
        st.warning(f"{symbol}: 财报链接取数失败 ({e})")
        return

    if not items:
        st.caption(f"{symbol}: 暂无可用的财报链接。")
        return

    lines = [
        f"- [{_md_link_text(item.title)}]({item.url}) · "
        f"{item.kind} · {item.date} · {item.source}"
        for item in items
    ]
    st.markdown("\n".join(lines))
    st.caption(
        "链接均指向官方原文: A股/北交所为巨潮资讯公告页, 港股为 HKEXnews PDF, "
        "澳股为 ASX 公告 PDF, 英股为 Companies House PDF, 日股为 TDnet PDF, "
        "韩股为 DART 公示页, 美股为 SEC EDGAR 披露文件; "
        "其它市场暂未接入。列表缓存 6 小时。"
    )


def _render_valuation() -> None:
    """估值指标子视图: 任意股票的最新 PE/PB/股息率 + 历史 PE/PB."""
    st.caption(
        "输入 A股/港股/美股/澳股/英股/日股/韩股代码, 查看最新 PE(TTM)、PB、"
        "股息率、最近财报链接, 以及 A股/港股/美股的历史 PE/PB 曲线。"
    )

    def _pick_valuation_symbol(code: str) -> None:
        st.session_state["valuation_symbol"] = code

    render_symbol_search(
        prefix="valuation",
        on_pick=_pick_valuation_symbol,
        domains=("cn", "global"),
    )

    c_code, c_range, c_force = st.columns(
        [3, 1, 1.2], vertical_alignment="bottom"
    )
    raw = c_code.text_input(
        "股票代码",
        value="601398.SS",
        key="valuation_symbol",
        placeholder="如: 601398 / 1398 / 0700.HK / AAPL / BHP.AX / BP.L / 7203.T",
    )
    months = c_range.selectbox(
        "范围",
        _MONTHS,
        index=3,
        format_func=lambda m: f"近 {m} 个月",
        key="valuation_months",
        **STATIC_SELECT_KW,
    )
    force = c_force.button(
        ":material/refresh: 强制刷新",
        key="valuation_force",
        help="忽略页面缓存、估值快照缓存与历史序列缓存, 立即重新取数",
    )
    if force:
        clear_valuation_caches()

    try:
        symbol = _normalize_valuation_input(raw)
    except ValueError as e:
        st.error(str(e))
        return

    snap = None
    try:
        with st.spinner(f"拉取 {symbol} 最新估值..."):
            snap = cached_valuation(symbol, refresh=force)
    except Exception as e:  # noqa: BLE001 - 快照失败仍可尝试历史曲线
        st.warning(f"{symbol}: 估值快照取数失败 ({e})")

    if snap is not None:
        _render_valuation_metrics(snap)

    st.divider()
    _render_filings(symbol, force)

    st.divider()
    _render_valuation_history(symbol, months, force)

    # A+H 股票: 在估值数据下方附加 AH 溢价 (非 A/H 标的不渲染)
    _render_ah_block(symbol, months, force)

    with st.expander("指标口径与数据源"):
        st.markdown(
            "- **PE (TTM)**: 滚动市盈率 = 股价 ÷ 最近 12 个月每股收益。"
            "亏损公司的 PE 为负, 不具备估值比较意义, 页面显示「—」。\n"
            "- **PB**: 市净率 = 股价 ÷ 每股净资产。负净资产时同样不展示。\n"
            "- **股息率 (TTM)**: 最近 12 个月已派息 ÷ 股价, 自选提醒也按这个口径。"
            "「股息率 (前瞻)」是数据源的年化预期值, 两者不可混用; "
            "「5 年平均股息率」用于判断当前股息率相对自身历史的高低。\n"
            "- **最新快照**: Yahoo Finance (yfinance), 6 小时缓存; A股/港股 yfinance "
            "失败时东财实时兜底 (现价/PB/市值/PE动)。东财快照没有 TTM 股息率，"
            "该字段按现有「实时行情」源顺序继续兜底 "
            "(IBKR / 长桥 / Yahoo / EODHD，无股息率的源自动跳过)。\n"
            "- **最新财报链接**: A股/北交所 巨潮资讯、港股 HKEXnews、"
            "澳股 ASX、英股 Companies House、日股 TDnet、韩股 DART、"
            "美股 SEC EDGAR 官方原文, 只保留定期报告 "
            "(年报/半年报/季报; 美股 10-K/10-Q/20-F/6-K/8-K 等), 6 小时缓存; "
            "德/加/新/巴等市场暂未接入。\n"
            "- **历史曲线**: akshare 百度股市通 (A股 / 港股 / 美股), "
            "按所选范围截断并缓存 6 小时。历史曲线目前提供 PE(TTM) 与 PB; "
            "股息率仅展示最新快照。\n"
            "- **A+H 股票**: 同一公司在 A 股与 H 股会因两地价差出现不同的 "
            "PE/PB/股息率; 价差本身见下方自动附加的 AH 溢价区块。"
        )


# ---------- AH 溢价 (A+H 股票在估值页下方自动附加) ----------


def _pair_for_symbol(symbol: str) -> ah_premium.AHPair | None:
    """A/H 代码 → 股票对; 非 A/H 代码或不在目录中返回 None."""
    if not symbol.endswith((".SS", ".SZ", ".BJ", ".HK")):
        return None
    try:
        pairs = cached_ah_pairs()
    except Exception:
        return None
    for pair in pairs:
        if symbol in (pair.a_symbol, pair.h_symbol):
            return pair
    return None


def _render_ah_block(symbol: str, months: int, force: bool) -> None:
    """A+H 股票在估值页下方自动附加 AH 溢价 (非 A/H 标的不显示)."""
    with st.spinner("检查 A+H 股票对..."):
        pair = _pair_for_symbol(symbol)
    if pair is None:
        return
    st.divider()
    st.subheader(f"AH 溢价 · {pair.name}")
    st.caption(
        f"{pair.a_symbol} / {pair.h_symbol} · "
        "溢价率 = A 股收盘 ÷ (H 股收盘 × 汇率) − 1; 正值 = A 股溢价"
    )
    try:
        with st.spinner(
            f"拉取 {pair.a_symbol} / {pair.h_symbol} 近 {months} 个月 AH 溢价..."
        ):
            series, meta = cached_ah_premium(
                pair.a_symbol,
                pair.h_symbol,
                months,
                refresh=force,
            )
    except Exception as e:  # noqa: BLE001 - 溢价失败不影响估值主体
        st.caption(f"AH 溢价数据暂不可用 ({e})")
        return
    if not isinstance(series, pd.DataFrame) or series.empty:
        st.caption("AH 溢价暂无有效数据。")
        return

    payload = charting.line_payload(
        series,
        value_col="premium_pct",
        title=f"{pair.name} · AH 溢价率 · 近 {months} 个月",
        series_name="AH 溢价率",
        precision=2,
        reference=0.0,
        reference_label="0% 同价",
        unit="%",
        green_up=settings.green_up(),
        height=380,
        init_bars=max(1, len(series)),
        query_id=f"ah:{pair.a_symbol}|{pair.h_symbol}|{months}",
    )
    _LINE_CHART(key="valuation_ah_chart", data=payload, height=380)

    summary = ah_premium.summarize_premium(series)
    with st.container(horizontal=True):
        st.metric(
            "最新溢价率",
            f"{summary['last_premium']:+.2f}%",
            delta=f"{summary['change_pp']:+.2f}pp",
            delta_color=settings.delta_color(),
        )
        st.metric("区间均值", f"{summary['mean']:+.2f}%")
        st.metric(f"区间最高 ({summary['high_date']})", f"{summary['high']:+.2f}%")
        st.metric(f"区间最低 ({summary['low_date']})", f"{summary['low']:+.2f}%")

    fx_txt = (
        f" · {meta['fx_pair']} {summary['fx_rate']:.4f}"
        if meta.get("fx_adjusted")
        else ""
    )
    st.caption(
        f"最新: A 股 {_fmt_price(summary['a_close'])} {meta['a_currency']} · "
        f"H 股 {_fmt_price(summary['h_close'])} {meta['h_currency']}"
        f"{fx_txt} → H 股折合 {_fmt_price(summary['h_close_cny'])} "
        f"{meta['a_currency']} · 溢价 {summary['last_premium']:+.2f}%"
    )
    st.caption(
        f"区间 {summary['first_date']} ~ {summary['last_date']} "
        f"({summary['bars']} 个 A 股交易日)，当前溢价处于区间 "
        f"{summary['percentile']:.0f}% 分位。"
        "A/H 均优先 akshare 前复权口径，H 股休市日取最近一个收盘价。"
    )

    with st.expander("查看 AH 明细数据 (最近 60 个交易日)"):
        detail = series.tail(60).copy()
        detail["date"] = pd.to_datetime(detail["date"]).dt.strftime("%Y-%m-%d")
        detail = detail.rename(
            columns={
                "date": "日期",
                "a_close": f"A股收盘 ({meta['a_currency']})",
                "h_close": f"H股收盘 ({meta['h_currency']})",
                "fx_rate": meta.get("fx_pair") or "汇率",
                "premium_pct": "溢价率 (%)",
            }
        )
        st.dataframe(detail, width="stretch", hide_index=True)
