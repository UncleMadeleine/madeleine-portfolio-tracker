"""「导入」页面: IBKR 账户 / 链上钱包 / 券商文件 三种来源统一入口.

每个来源独立 查询/解析 → 预览 → 确认导入; 导入方式全页共享:
  追加合并  按代码更新数量/成本, 新代码追加, 其余持仓保留
  覆盖全部  清空现有持仓后写入

合并与写盘逻辑在 tracker.importer, 与 CLI `tracker import <来源>` 一致.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pandas as pd
import streamlit as st

from tracker import importer, longport as longport_mod, storage
from tracker.storage import CorruptDataError
from tracker.ui import theme
from tracker.ui.widgets import STATIC_SELECT_KW
from tracker.ui.issues import render_issue_summary

_MODE_LABELS = {
    importer.MODE_APPEND: "追加合并",
    importer.MODE_OVERWRITE: "覆盖全部",
}
_WALLET_BASES = ["USD", "USDT", "USDC", "EUR", "CNY"]


def render_import_page(on_saved=None) -> None:
    """导入页入口; on_saved: 写入成功后的回调 (app.py 用于清行情缓存)."""
    theme.page_header("数据导入", eyebrow="IMPORT")
    st.caption(
        "三个来源可分别导入: 「追加合并」按代码更新数量/成本并追加新代码 "
        "(其余持仓保留); 「覆盖全部」清空后重写。"
    )
    choice = st.segmented_control(
        "导入方式",
        list(_MODE_LABELS.values()),
        default=_MODE_LABELS[importer.MODE_APPEND],
        key="import_mode",
    )
    mode = (
        importer.MODE_OVERWRITE
        if choice == _MODE_LABELS[importer.MODE_OVERWRITE]
        else importer.MODE_APPEND
    )
    if mode == importer.MODE_OVERWRITE:
        st.warning(
            "覆盖模式将清空现有持仓再写入。",
            icon=":material/warning:",
        )

    with st.container(key="import_source_tabs"):
        tab_ibkr, tab_lp, tab_wallet, tab_file = st.tabs(
            [
                ":material/account_balance: IBKR 账户",
                ":material/candlestick_chart: 长桥账户",
                ":material/account_balance_wallet: 链上钱包",
                ":material/description: 券商文件",
            ]
        )
        with tab_ibkr:
            _ibkr_section(mode, on_saved)
        with tab_lp:
            _longport_section(mode, on_saved)
        with tab_wallet:
            _wallet_section(mode, on_saved)
        with tab_file:
            _file_section(mode, on_saved)


# ---------------------------------------------------------------------------
# IBKR 账户
# ---------------------------------------------------------------------------


def _ibkr_section(mode: str, on_saved) -> None:
    st.caption("从本机 IB Gateway / TWS 读取账户股票持仓 (连接参数见 ibkr.json)。")
    gw = st.selectbox(
        "Gateway 模式",
        ["按配置", "paper 模拟 (4002)", "live 实盘 (4001)"],
        key="imp_ibkr_gw",
        help="对应 ibkr.json 的 mode; 「按配置」不覆盖配置文件",
        **STATIC_SELECT_KW,
    )
    gw_mode = {"paper 模拟 (4002)": "paper", "live 实盘 (4001)": "live"}.get(gw)
    # 切换 paper/live 后旧预览对应的是另一个账户: 直接丢弃, 避免直接用旧
    # paper 持仓点击确认却以为导入的是 live (与钱包参数变化同口径)。
    pending = st.session_state.get("imp_ibkr")
    if pending and pending.get("mode") != gw_mode:
        st.session_state.pop("imp_ibkr", None)
        st.info("Gateway 模式已改变, 请重新点击「获取账户持仓」。")
    if st.button("获取账户持仓", icon=":material/sync:", key="imp_ibkr_fetch"):
        with st.spinner("正在连接 IB Gateway..."):
            try:
                rows, skipped = importer.collect_ibkr(mode=gw_mode)
            except Exception as e:
                st.session_state.pop("imp_ibkr", None)
                st.error(f"{e} — 请确认 IB Gateway 已登录运行, 且 API 连接已启用。")
            else:
                st.session_state["imp_ibkr"] = {
                    "rows": rows,
                    "skipped": skipped,
                    "mode": gw_mode,
                }
    _preview_and_confirm(
        "imp_ibkr",
        mode,
        on_saved,
        note="avg_cost 为 IBKR 报告的合约货币每股均价 (含佣金); 英股 (LSE 主板) IBKR 以便士报价, 已自动 ÷100 折成英镑。仅供估算。",
    )


def _longport_section(mode: str, on_saved) -> None:
    st.caption(
        "从长桥 (LongPort) 账户读取证券持仓 (港股/美股/A股)。首次使用需登录长桥账户"
        " (OAuth 浏览器授权, token 本地保存并自动刷新); 连接配置见 longport.json。"
    )
    from .longport_login import render_login_section

    render_login_section(key_prefix="imp_lp")
    st.divider()
    if st.button("获取账户持仓", icon=":material/sync:", key="imp_lp_fetch"):
        with st.spinner("正在读取长桥账户..."):
            try:
                rows, skipped = importer.collect_longport()
            except Exception as e:
                st.session_state.pop("imp_longport", None)
                st.error(f"{e} — 请先完成上方登录, 或检查 longport.json 配置。")
            else:
                st.session_state["imp_longport"] = {"rows": rows, "skipped": skipped}
    _preview_and_confirm(
        "imp_longport",
        mode,
        on_saved,
        note="avg_cost 为长桥报告的合约货币成本价 (按账户设置的平均/摊薄口径), 仅供估算。",
    )

    st.divider()
    _longport_watchlist_section()


def _longport_watchlist_section() -> None:
    """长桥自选分组 → watchlist.json 导入 (独立于持仓导入的写盘目标)."""
    st.caption(
        "导入长桥账户**自选分组**: 每个分组映射为自选的一个列表, 代码归一为 "
        "Yahoo 规范 (700.HK→0700.HK / TAP.A.US→TAP-A 等); 已有条目的阈值/备注"
        "保留, 仅并列表归属; 重复导入幂等。"
    )
    if st.button(
        "获取自选分组", icon=":material/star:", key="imp_lp_wl_fetch"
    ):
        with st.spinner("正在读取长桥自选..."):
            try:
                groups = longport_mod.fetch_watchlist_groups()
                rows, skipped = longport_mod.watchlist_to_rows(groups)
            except Exception as e:
                st.session_state.pop("imp_lp_wl", None)
                st.error(f"{e} — 请先完成上方登录, 或检查 longport.json 配置。")
            else:
                st.session_state["imp_lp_wl"] = {
                    "rows": rows,
                    "skipped": skipped,
                    "groups": len(groups),
                }
    payload = st.session_state.get("imp_lp_wl")
    if not payload:
        return
    render_issue_summary(
        payload.get("skipped", []),
        noun="自选导入跳过项",
        details_label="查看跳过明细",
        key="imp_lp_wl_issues",
    )
    rows = payload.get("rows", [])
    if not rows:
        st.caption("未发现可导入的自选。")
        return
    df = pd.DataFrame(rows)
    df["lists"] = df["lists"].apply(lambda v: ", ".join(v))
    st.dataframe(df, width="stretch", hide_index=True)
    st.caption(f"共 {payload.get('groups', '?')} 组 {len(rows)} 个规范代码。")
    if st.button(
        f"确认导入自选 ({_MODE_LABELS[importer.MODE_APPEND]})",
        icon=":material/star_outline:",
        key="imp_lp_wl_confirm",
    ):
        try:
            with storage.edit_watchlist(storage.WATCHLIST_PATH) as data:
                merged, stats = importer.merge_watchlist(
                    data.get("watchlist", []), rows, importer.MODE_APPEND
                )
                data["watchlist"] = merged
        except (CorruptDataError, OSError) as e:  # DataFileLocked 是 OSError 子类
            # watchlist.json 损坏且 .bak 也损坏 / 只读/被锁: 给可读错误而不是
            # 整页 traceback (与下方持仓导入 _preview_and_confirm 同口径)。
            st.error(f"自选导入失败: {e}")
            return
        st.session_state.pop("imp_lp_wl", None)
        st.toast(
            f"自选导入完成: 新增 {len(stats['added'])} · "
            f"更新 {len(stats['updated'])}, 共 {len(merged)} 条"
        )
        st.rerun()


def _wallet_section(mode: str, on_saved) -> None:
    st.caption(
        "通过链上公钥/地址查询余额后导入组合。仅读操作, 无需私钥。"
        "支持: eth, bsc, polygon, arbitrum, avalanche, tron, solana"
    )
    st.caption(
        "想看该地址的**历史净值曲线**？打开侧栏「钱包净值」页, 或运行 "
        "`tracker wallet-nav <chain> <address> --days 180`。"
    )
    from tracker import wallet as wallet_mod

    w_chain = st.selectbox(
        "链",
        sorted(wallet_mod._SUPPORTED_CHAINS),
        format_func=lambda c: wallet_mod.CHAIN_LABELS.get(c, c),
        key="imp_wallet_chain",
        **STATIC_SELECT_KW,
    )
    w_addr = st.text_input(
        "地址 (EVM: 0x+40位hex; TRON: 'T'开头34字符; Solana: base58)",
        placeholder="0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045",
        key="imp_wallet_addr",
    )
    w_base = st.selectbox(
        "计价货币",
        _WALLET_BASES,
        key="imp_wallet_base",
        help="USDT/USDC 与 USD 等价估值 (稳定币口径), 生成的代码统一为 TOKEN-USD; "
        "EUR/CNY 按对应法币计价。",
        **STATIC_SELECT_KW,
    )
    if st.button("查询余额", icon=":material/search:", key="imp_wallet_query"):
        if not w_addr.strip():
            st.warning("请输入链上地址")
        else:
            with st.spinner(f"正在查询 {w_chain} 链..."):
                try:
                    rows, errors, raw = importer.collect_wallet(
                        w_chain, w_addr.strip(), base_currency=w_base
                    )
                except ValueError as e:
                    st.session_state.pop("imp_wallet", None)
                    st.error(str(e))
                except (RuntimeError, FileNotFoundError) as e:
                    st.session_state.pop("imp_wallet", None)
                    st.error(f"RPC 查询失败: {e}")
                else:
                    st.session_state["imp_wallet"] = {
                        "rows": rows,
                        # 查询失败 + 信息性提示都展示; prune 只由真正的查询
                        # 失败阻断 (质押/wSOL/空投代币等提示不影响余额完整性)。
                        "skipped": errors + list(raw.get("notes", [])),
                        "preview": raw.get("holdings", []),
                        # 查询无失败时才允许清理该地址已归零/下架的旧持仓
                        "prune_source": (
                            importer.wallet_source(raw) if not errors else None
                        ),
                        # 记下产生这份预览的参数: 用户改地址/链/计价后若直接
                        # 点确认, 旧预览会以新参数的名义导入另一地址的资产。
                        "signature": (w_chain, w_addr.strip(), w_base),
                    }
    # 表单参数已变: 丢弃旧预览, 强制重新查询。否则确认按钮仍会用旧 rows
    # 导入上一次地址/计价的结果 (界面上却显示新参数)。
    _pending = st.session_state.get("imp_wallet")
    _current_sig = (w_chain, w_addr.strip(), w_base)
    if _pending and _pending.get("signature") != _current_sig:
        st.session_state.pop("imp_wallet", None)
        if _pending:
            st.info("查询参数已改变, 请重新点击「查询余额」。")
    _preview_and_confirm(
        "imp_wallet",
        mode,
        on_saved,
        note="avg_cost 未设置, 导入后请在持仓管理中补填。",
    )


# ---------------------------------------------------------------------------
# 券商文件
# ---------------------------------------------------------------------------


def _file_section(mode: str, on_saved) -> None:
    st.caption(
        "导入券商客户端导出的持仓文件 (同花顺/通达信/华泰/东财/QMT 等, "
        "CSV 或 Excel); A股代码自动映射为 Yahoo 后缀 (.SS/.SZ/.BJ)。"
    )
    up = st.file_uploader("持仓文件", type=["csv", "xlsx", "xls"], key="imp_file_up")
    if up is None:
        st.session_state.pop("imp_file", None)
        st.session_state.pop("imp_file_sig", None)
        return
    # file_id 由 Streamlit 为每次上传分配: 同名同大小的另一个文件 (重新导出
    # 的券商报告) 内容不同但 (name, size) 相同, 只按两者判断会沿用上一次
    # 解析结果, 确认后写入错误持仓。
    sig = (up.name, up.size, getattr(up, "file_id", None))
    if st.session_state.get("imp_file_sig") != sig:
        suffix = Path(up.name).suffix or ".csv"
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                tmp.write(up.getbuffer())
                tmp_path = tmp.name
            rows, skipped = importer.collect_ashare_file(tmp_path)
        except Exception as e:
            rows, skipped = [], [str(e)]
        finally:
            if tmp_path:
                Path(tmp_path).unlink(missing_ok=True)
        st.session_state["imp_file"] = {"rows": rows, "skipped": skipped}
        st.session_state["imp_file_sig"] = sig
    _preview_and_confirm(
        "imp_file",
        mode,
        on_saved,
        note="avg_cost 为券商导出的成本价 (当地货币), 仅供估算。",
    )


# ---------------------------------------------------------------------------
# 预览 + 确认导入 (三来源共用)
# ---------------------------------------------------------------------------


def _preview_and_confirm(state_key: str, mode: str, on_saved, note: str = "") -> None:
    payload = st.session_state.get(state_key)
    if not payload:
        return
    rows = payload.get("rows", [])
    prune_source = payload.get("prune_source")
    render_issue_summary(
        payload.get("skipped", []),
        noun="导入跳过项",
        details_label="查看跳过明细",
        key=f"{state_key}_issues",
    )
    if not rows and not prune_source:
        st.caption("未发现可导入的持仓。")
        return
    if not rows:
        st.caption("该地址当前余额为 0，确认后将清理此前导入的持仓。")
    else:
        st.dataframe(
            pd.DataFrame(payload.get("preview") or rows),
            width="stretch",
            hide_index=True,
        )
    if note:
        st.caption(note)
    if st.button(
        f"确认导入 ({_MODE_LABELS[mode]})",
        icon=":material/download_done:",
        key=f"{state_key}_confirm",
    ):
        try:
            # 统一走 importer.apply_import: 读-改-写在同一把文件锁内完成。
            # 旧写法先 load_portfolio 再 merge 再 save_portfolio, 读在锁外,
            # 与并发的 CLI/其它页面编辑会互相覆盖 (静默丢持仓)。
            result = importer.apply_import(
                rows,
                storage.PORTFOLIO_PATH,
                mode=mode,
                prune_source=payload.get("prune_source"),
            )
        except (CorruptDataError, OSError) as e:  # DataFileLocked 是 OSError 子类
            # portfolio.json 损坏且 .bak 也损坏 / 只读: 可读错误而不是整页
            # traceback (用户此时需要的是知道去修数据文件)
            st.error(f"导入失败: {e}")
            return
        st.session_state.pop(state_key, None)
        # 同时清掉上传文件指纹: 否则同一个文件在 rerun 后仍被判定为"已解析",
        # 但 payload 已被 pop, 预览/确认按钮消失, 用户必须重新上传才能再导入。
        st.session_state.pop(f"{state_key}_sig", None)
        if callable(on_saved):
            on_saved()
        st.toast(
            f"{_MODE_LABELS[mode]}完成: 新增 {len(result['added'])} · "
            f"更新 {len(result['updated'])}, 共 {result['total']} 条持仓"
        )
        st.rerun()
