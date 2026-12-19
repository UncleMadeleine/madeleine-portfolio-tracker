"""跨页面复用的标的名搜索控件 (K线 / 基本面 / 对比等).

输入代码或名称片段 → provider 分域搜索 → 按市场分组下拉展示；选中后通过
``on_pick(code)`` 回写调用方的 widget 状态，由 Streamlit 下一轮重跑生效。
``on_pick`` 在 selectbox 的 on_change 回调里执行，此时本轮后续 widget 还没
实例化，因此可以安全写入它们的 key。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict

import streamlit as st

from tracker import search
from tracker.providers import PROVIDERS
from tracker.ui.widgets import STATIC_SELECT_KW

_LABELS = {
    "cn": "🇨🇳 A股/北交所",
    "global": "🌐 美股/港股",
    "crypto": "🪙 加密货币",
}


def render_symbol_search(
    *,
    prefix: str,
    on_pick: Callable[[str], None],
    domains: tuple[str, ...] | None = None,
    query_label: str | None = None,
) -> None:
    """渲染搜索框 + 分域结果下拉.

    prefix 区分多入口 widget key (单只查询/走势对比/基本面估值);
    domains 限定搜索域 (如 ``("crypto",)`` 只搜加密货币), None 为全三域;
    限定域时只调用对应 provider.search(), 不触碰其它市场接口。
    """
    sq = st.text_input(
        query_label or "搜索股票 (代码或名称)",
        value="",
        key=f"{prefix}_search_query",
        placeholder="如: 苹果 · 腾讯 · 茅台 · AAPL · 0700 · BTC",
        help="输入代码或名称片段, 各市场分组展示匹配结果, 选中即可填入",
    )
    sq = (sq or "").strip()

    # 下拉框 key 带递增 epoch: 选中结果或换搜索词后必须换 key 重建 widget。
    # 只删 session_state[key] 在真实浏览器里不会清掉 BaseWeb select 的已选
    # 展示值 (同一 key 会保留旧选择), 导致连续搜索时旧选项残留/新结果选不中;
    # 换 key 后前端旧控件销毁, 新搜索词永远从空选择开始。
    nonce_key = f"{prefix}_search_epoch"
    last_query_key = f"{prefix}_search_last_query"
    epoch = int(st.session_state.get(nonce_key, 0))
    if st.session_state.get(last_query_key) != sq:
        epoch += 1
        st.session_state[nonce_key] = epoch
        st.session_state[last_query_key] = sq
    if not sq:
        return
    if domains is None:
        grouped = search.search_grouped(sq, limit_per_domain=8)
    else:
        grouped = {t: [] for t in search.search_grouped("").keys()}
        for t in domains:
            try:
                grouped[t] = [
                    asdict(e) for e in PROVIDERS[t].search(sq, limit=8)
                ]
            except Exception:
                grouped[t] = []

    total = sum(len(v) for v in grouped.values())
    if not total:
        st.caption("无匹配结果 —— 可直接在下方代码框输入完整代码")
        return
    for t, items in grouped.items():
        if not items:
            continue
        options = [f"{r['code']} · {r['name']}" for r in items]
        code_by_opt = dict(zip(options, [r["code"] for r in items]))
        key = f"{prefix}_search_select_{t}_{epoch}"

        def _pick(key=key, code_by_opt=code_by_opt):
            # key 必须绑默认参数: on_change 回调延迟执行时, 循环变量 key 已被
            # 覆盖成最后一个非空域的 key, 不绑会读到别的下拉框的值 (选中失效)
            code = code_by_opt.get(st.session_state.get(key))
            if code:
                on_pick(code)
            st.session_state[nonce_key] = (
                int(st.session_state.get(nonce_key, 0)) + 1
            )
            st.session_state.pop(key, None)  # 清旧控件状态, 下次用新 key 重建

        st.selectbox(
            _LABELS[t],
            options,
            index=None,
            key=key,
            on_change=_pick,
            placeholder=f"{len(options)} 条匹配, 选择以填入代码...",
            **STATIC_SELECT_KW,
        )
