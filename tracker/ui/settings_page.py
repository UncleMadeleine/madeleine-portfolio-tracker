"""「设置」页面: 基础货币 / 涨跌配色 / 数据源偏好与回退顺序.

顺序编辑器见 ``tracker/ui/source_order_ui.py``; 本页只负责把当前设置
(EODHD 角色 / 旧版快捷偏好) 传给编辑器并展示生效链路。
"""

from __future__ import annotations

import streamlit as st

from . import settings as S, theme
from .source_order_ui import render_source_order_editor
from .widgets import STATIC_SELECT_KW
from tracker import eodhd as eodhd_mod
from tracker import source_order as so
from tracker import storage
from tracker.storage import CorruptDataError, DataFileLocked

_COLOR_SAMPLE_PCT = "+2.35%"


def _eodhd_quotes_mode(eodhd_cfg: dict) -> str:
    """EODHD 实时行情角色 (off 必须保留, 不能当成 fallback).

    下方「生效链路」用 off 判断 EODHD 是否真的会参与实时行情; eodhd.json
    明确配置 quotes=off 时, 取数链会跳过 EODHD, 展示层也必须一致。
    """
    mode = str(eodhd_cfg.get("quotes") or "fallback").strip().lower()
    return mode if mode in ("off", "fallback", "primary") else "fallback"


def _effective_chain_lines(
    settings: dict, eodhd_cfg: dict, eodhd_ok: bool
) -> list[str]:
    """「当前生效链路」展示行 (只列出本次真正会执行的源).

    开关关闭的 IBKR/长桥跳过; EODHD 未配置 token 或 quotes=off 时实际取数
    也会被跳过, 展示层必须一致 (否则用户会误以为切换没生效)。
    """
    quotes_mode = _eodhd_quotes_mode(eodhd_cfg)
    history_mode = str(eodhd_cfg.get("priority") or "primary")
    if history_mode not in ("primary", "fallback"):
        history_mode = "primary"

    def _order_for(domain: str, channel: str) -> list[str]:
        return so.display_order(
            domain,
            channel,
            prefer_akshare=bool(settings["prefer_akshare"]),
            crypto_source=str(settings["crypto_source"]),
            eodhd_quotes=quotes_mode,
            eodhd_priority=history_mode,
        )

    eodhd_quote_ok = eodhd_ok and quotes_mode != "off"
    lines: list[str] = []
    for domain in so.DOMAIN_ORDER:
        for channel in so.CHANNEL_ORDER:
            if not so.CATALOG[domain].get(channel):
                continue
            ids = [
                s
                for s in _order_for(domain, channel)
                if not (s == "ibkr" and not settings["use_ibkr"])
                and not (s == "longport" and not settings["use_longport"])
                and not (s == "eodhd" and not eodhd_ok)
                and not (s == "eodhd" and channel == "quote" and not eodhd_quote_ok)
            ]
            lines.append(
                f"**{so.DOMAIN_META[domain][0]} · {so.CHANNEL_LABELS[channel]}**: "
                + so.chain_text(ids)
            )
    lines.append(
        "**汇率**: "
        + (
            "IBKR → CFETS → yfinance"
            if settings.get("use_ibkr_fx")
            else "CFETS → yfinance"
        )
    )
    return lines


def render_settings_page() -> None:
    """设置页: 即改即存 (on_change 回调落盘), 其余页面每次 rerun 读 settings.json."""
    settings = storage.load_settings(storage.SETTINGS_PATH)
    eodhd_cfg = eodhd_mod.load_config()
    eodhd_ok = eodhd_mod.available(eodhd_cfg)
    # 带 key 的 widget 一旦进入 session_state, 之后每次渲染都忽略 value=/index=,
    # 只用 session_state 里的值。若 settings.json 被别处改动 (另一标签页 / CLI /
    # 手改文件), 不同步就会显示旧值, 且 on_change 回调按 session_state 旧值写回,
    # 把别处的改动静默覆盖。这里在渲染前用最新 settings 校正 session_state:
    # 本会话 on_change 是「即改即存 + rerun」, 重读的 settings 已与 session_state
    # 一致 (同步为 no-op); 只有外部改动才会触发校正, 不会回退用户正在做的修改。
    for _k, _v in (
        ("set_color_scheme", settings["color_scheme"]),
        ("set_use_ibkr", settings["use_ibkr"]),
        ("set_use_ibkr_fx", bool(settings.get("use_ibkr_fx"))),
        ("set_use_longport", bool(settings.get("use_longport"))),
        ("set_use_eodhd", bool(eodhd_cfg.get("enabled"))),
    ):
        if st.session_state.get(_k) != _v:
            st.session_state[_k] = _v
    # on_change 回调在页面重跑前执行, 此时上面这次「外部改动同步」还没发生。
    # 记下本轮渲染刚校正过的值, _save_display 只写「用户本次真正改动」的键,
    # 其余键用磁盘最新值, 避免把另一标签页/CLI 刚改的设置回滚。
    st.session_state["_settings_synced"] = {
        k: st.session_state.get(k)
        for k in (
            "set_color_scheme",
            "set_use_ibkr",
            "set_use_ibkr_fx",
            "set_use_longport",
        )
    }
    theme.page_header("设置", eyebrow="SETTINGS")
    st.caption(
        "设置保存到项目根目录 settings.json, 全部页面生效; 基础货币另存于 portfolio.json。"
    )

    # ---- 显示 ----
    st.markdown("#### 显示")
    up_tag, down_tag = S.up_down_tags(settings)
    up_hex, down_hex = S.up_down_colors(settings)
    cur = f":{up_tag}[▲ {_COLOR_SAMPLE_PCT}] · :{down_tag}[▼ −1.20%]"
    st.markdown(
        f"当前配色: {cur}", help=f"涨 {up_hex} / 跌 {down_hex} · 与 K线图配色一致"
    )
    st.radio(
        "涨跌配色",
        list(S.SCHEME_LABELS),
        format_func=lambda v: S.SCHEME_LABELS[v],
        index=0 if settings["color_scheme"] == S.SCHEME_CN else 1,
        key="set_color_scheme",
        on_change=_save_display,
        help="全局生效: K线图、多股对比、盈亏数字与自选状态颜色",
    )

    # ---- 数据源 ----
    st.markdown("#### 数据源")

    chain_lines = _effective_chain_lines(settings, eodhd_cfg, eodhd_ok)
    st.caption(
        "当前生效链路 (失败自动落到下一源):  \n" + "  \n".join(chain_lines)
    )
    st.caption(
        "每个代码实际命中的源见「组合」页持仓/自选表的**数据来源**列; "
        "实时行情缓存 5 分钟, 下方开关或顺序调整后自动清空以立即生效。"
    )
    st.toggle(
        "IBKR 行情 (需本机 IB Gateway)",
        value=settings["use_ibkr"],
        key="set_use_ibkr",
        on_change=_save_display,
        help="启用后按下方「回退顺序」中的位置执行 (拖到最前才优先), 失败自动落到下一源。"
        "有订阅则为实时。连接参数见 ibkr.json (mode: paper=4002 / live=4001); "
        "汇率是否走 IBKR 由下方单独开关控制。",
    )
    st.toggle(
        "IBKR 汇率 (需 IDEALPRO 外汇行情包)",
        value=bool(settings.get("use_ibkr_fx")),
        key="set_use_ibkr_fx",
        on_change=_save_display,
        help="IBKR 外汇行情需在 Client Portal 单独订阅 IDEALPRO (延迟行情不覆盖外汇); "
        "未订阅会报 Error 10089。默认关闭, 关闭时汇率只走 CFETS → yfinance, "
        "不受上方「IBKR 行情」开关影响。",
    )
    st.toggle(
        "长桥行情 (需长桥账户)",
        value=bool(settings.get("use_longport")),
        key="set_use_longport",
        on_change=_save_display,
        help="启用后按下方「回退顺序」中的位置执行 (拖到最前才优先), 失败自动落到下一源。"
        "需先登录: 在「导入」页长桥标签完成 OAuth 授权; 连接配置见 longport.json。",
    )
    st.toggle(
        "EODHD 付费数据源 (BYOK)",
        value=bool(eodhd_cfg.get("enabled")),
        key="set_use_eodhd",
        on_change=_save_eodhd,
        help="需自备 EODHD API token (写入 eodhd.json 或 env TRACKER_EODHD_TOKEN)。"
        "具体位置由下方「回退顺序」决定, 显式顺序优先于 eodhd.json 的 priority / quotes 角色;"
        "quotes=off 仍会禁用实时行情。未配置 token 时开关无效。",
    )
    if eodhd_ok:
        st.caption(
            f"EODHD 已就绪 (token {eodhd_mod.status().get('token_masked') or '已配置'}): "
            f"默认链角色 历史 {eodhd_cfg['priority']} / 行情 {eodhd_cfg['quotes']}"
            " (下方显式顺序优先); 可用 `tracker eodhd test AAPL` 自检。"
        )
    else:
        st.caption(
            f"EODHD 未启用: {eodhd_mod.unavailable_reason(eodhd_cfg)}。"
            f"配置见 {eodhd_cfg['_path']} (或 `tracker eodhd status`)。"
        )
    with st.expander("EODHD token (BYOK)", expanded=False):
        st.caption(
            "token 只写入本地 eodhd.json (文件权限 0600), 不会上传到任何地方; "
            "也可用环境变量 TRACKER_EODHD_TOKEN 注入 (优先生效)。"
        )
        _tok = st.text_input(
            "API token",
            type="password",
            key="set_eodhd_token_input",
            placeholder="粘贴 token 后点击下方保存",
            help="EODHD Dashboard → API token; 免费套餐每天 20 次调用。",
        )
        _c1, _c2 = st.columns(2)
        if _c1.button("保存 token", key="set_eodhd_save"):
            if not str(_tok or "").strip():
                st.warning("token 为空: 如需清除请点「清除 token」。")
            else:
                try:
                    eodhd_mod.set_token(str(_tok))
                except OSError as e:
                    st.error(f"eodhd.json 写入失败: {e}")
                else:
                    _clear_source_caches()
                    st.toast("EODHD token 已保存")
                    st.rerun()
        if _c2.button("清除 token", key="set_eodhd_clear"):
            try:
                eodhd_mod.set_token("")
            except OSError as e:
                st.error(f"eodhd.json 写入失败: {e}")
            else:
                _clear_source_caches()
                st.toast("EODHD token 已清除")
                st.rerun()
    st.markdown("#### 回退顺序")
    st.caption(
        "拖动调整每个 provider 的数据源顺序（自动保存）；也可用每行的 "
        "↑/↓ 按钮或 Alt/Ctrl + ↑/↓ 键盘操作。列表从上到下即取数优先级，"
        "IBKR / 长桥也在其中，失败的源自动落到下一项。"
    )
    render_source_order_editor(settings, eodhd_cfg, eodhd_ok)
    with st.expander(
        "长桥账户登录",
        expanded=bool(settings.get("use_longport")) and not settings.get("use_ibkr"),
    ):
        from .longport_login import login_state_label, render_login_section

        st.caption(f"当前状态: {login_state_label()}")
        render_login_section(key_prefix="set_lp")

    # ---- 基础货币 ----
    st.markdown("#### 基础货币")
    portfolio = storage.load_portfolio(storage.PORTFOLIO_PATH)
    saved_base = portfolio.get("base_currency", "CNY")
    # 保存值可能来自 CLI/手改 (如 JPY), 不在常用列表里。直接把它塞进
    # selectbox 的 session_state 会让 Streamlit 回退显示第一项 (CNY),
    # 页面看起来像已切成 CNY, 实际组合仍按 JPY 估值。把它临时加入选项。
    base_options = list(S.BASE_CURRENCIES)
    if saved_base not in base_options:
        base_options.append(saved_base)
    if st.session_state.get("set_base_currency") != saved_base:
        st.session_state["set_base_currency"] = saved_base
    st.selectbox(
        "基础货币",
        base_options,
        index=base_options.index(saved_base),
        key="set_base_currency",
        on_change=_save_base,
        help="组合市值/盈亏的换算货币; CLI snapshot 默认也读取该值",
        **STATIC_SELECT_KW,
    )
    if saved_base not in S.BASE_CURRENCIES:
        st.info(
            f"portfolio.json 的基础货币 {saved_base} 不在常用列表, 已临时加入选项; "
            "可保留或改为常用货币。"
        )

    _render_webdav_status()


def _render_webdav_status() -> None:
    """展示 WebDAV 同步状态 (只读, 不联网; 冲突/错误直接提示)."""
    from tracker import webdav

    cfg = webdav.load_config()
    if not cfg.get("enabled") or not cfg.get("url"):
        st.markdown("#### WebDAV 同步")
        st.caption(
            "未启用: portfolio.json / watchlist.json 仅在本地。"
            "如需多设备共用, 配置 webdav.json 后重启页面; "
            "可先用 `tracker webdav status --check` 检查连通性。"
        )
        return

    info = webdav.status(
        {
            "portfolio.json": storage.PORTFOLIO_PATH,
            "watchlist.json": storage.WATCHLIST_PATH,
        }
    )
    st.markdown("#### WebDAV 同步")
    st.caption(
        f"远端: {info['url']} · 冲突策略: {info['conflict']} · "
        f"自动拉取间隔: {info['poll_interval']:.0f}s"
    )
    for name, f in info["files"].items():
        if f.get("conflict"):
            st.error(f"{name} 同步冲突: {f['conflict'].get('message', '')}")
        elif f.get("last_error"):
            st.warning(f"{name} 最近同步失败: {f['last_error']}")
        elif f["in_sync"]:
            st.caption(f"✅ {name}: 已与远端同步")
        else:
            st.caption(f"⏳ {name}: 等待首次同步 (`tracker webdav pull/push --force`)")


def _clear_source_caches() -> None:
    """数据源偏好/凭据变化: 清行情、汇率、K线磁盘/内存缓存与进程内负缓存."""
    from tracker.cache import clear_fundamentals, clear_fx, clear_ohlc, clear_quotes

    failures: list[str] = []

    def _try(label: str, fn) -> None:
        # 缓存清理是尽力而为: SQLite 忙/只读时 cache.clear_* 会抛 RuntimeError,
        # 不能因此让设置页在「设置已保存」之后显示一整页 traceback。
        try:
            fn()
        except (RuntimeError, OSError) as e:
            failures.append(f"{label}: {e}")

    _try("行情", clear_quotes)
    # EODHD fundamentals 角色/PB 数据源切换后, 6h 基本面缓存也要失效
    _try("基本面", clear_fundamentals)
    # 汇率磁盘缓存同 key 不含数据源偏好: IBKR 开关变化后不清会继续用
    # CFETS/yfinance 旧汇率, 必须一并清
    _try("汇率", clear_fx)
    # K线(OHLC) 磁盘缓存键只有 symbol+months、不含源偏好: 不清会命中上一个
    # 源的旧K线 (含跨会话/刷新后的首次查询), 必须一并清
    _try("K线磁盘", clear_ohlc)
    # 进程内负缓存只按代码记、不记源链路: 旧偏好下失败的代码会在 TTL 内
    # 继续挡住新链路 ("近期全部数据源失败 (负缓存)"), 必须一起清
    from tracker.providers.orchestration import neg_clear_all

    _try("负缓存", neg_clear_all)
    from tracker.ui.fundamentals_page import clear_ah_caches, clear_valuation_caches
    from tracker.ui.index_page import cached_index_kline
    from tracker.ui.kline_page import clear_kline_caches
    from tracker.ui.portfolio_page import cached_fx, cached_quotes

    _try("K线内存", clear_kline_caches)
    # 基本面页的 AH 溢价曲线同样走历史源链 (A/H K线 + 汇率), 源顺序/开关
    # 变化后 30 分钟缓存不清会继续显示旧源结果; 目录缓存 1h 一并清。
    _try("基本面页", clear_ah_caches)
    # 估值快照/历史曲线不进行情/K线缓存: 数据源偏好或凭据变化后单独清,
    # 否则页面 6 小时内仍展示旧链路结果。
    _try("估值指标", clear_valuation_caches)
    # 指数页的 st.cache_data 不经过 clear_kline_caches: source_order.index
    # 调整后 30 分钟内仍会显示旧源结果, 必须单独清
    _try("指数K线内存", cached_index_kline.clear)
    # 汇率页面缓存 (st.cache_data) 同样要清: 磁盘汇率缓存已清, 不清这个
    # 的话 IBKR 开关切换后 10 分钟内仍返回旧源 (CFETS/yfinance) 汇率
    _try("行情内存", cached_quotes.clear)
    _try("汇率内存", cached_fx.clear)
    for message in failures:
        st.warning(f"缓存清理失败 ({message})")


def _save_eodhd() -> None:
    """设置页 EODHD 开关: 只改 eodhd.json 的 enabled, 不碰 token."""
    enabled = bool(st.session_state.get("set_use_eodhd"))
    try:
        eodhd_mod.set_enabled(enabled)
    except OSError as e:
        st.error(f"eodhd.json 写入失败: {e}")
        return
    _clear_source_caches()
    if enabled and not eodhd_mod.status()["token_present"]:
        st.warning("EODHD 已启用, 但尚未配置 token —— 取数仍走默认源。")
    st.toast("EODHD 设置已保存")


def _save_display() -> None:
    """保存显示与数据源设置; 只写本次用户真正改动过的键.

    同一设置页可能开在多个标签页: 另一个标签页/CLI 改了数据源偏好后, 本页
    on_change 回调里 session_state 仍是旧值。若照旧把全部键写回, 就会把对方
    刚改的值静默回滚。这里以磁盘最新值为底, 只覆盖相对本轮渲染基线发生变化
    的键 (即用户刚刚操作的那个控件)。
    """
    old = storage.load_settings(storage.SETTINGS_PATH)
    # 只把手动改动的键交给 save_settings。save_settings 会在持锁后重新读取
    # 磁盘并合并, 因此未传入的键 (包括另一个标签页/CLI 刚写入的值) 会原样保留。
    # 不能像旧写法那样把回调开头读到的整份 old 一起传回去: 读盘与加锁之间的
    # 外部改动会被这份陈旧快照覆盖, 与「只写本次真正改动的键」的承诺相反。
    payload: dict = {}
    synced = st.session_state.get("_settings_synced") or {}
    changed_keys = [
        k for k in synced if st.session_state.get(k) != synced.get(k)
    ]
    for key in changed_keys:
        if key == "set_color_scheme":
            scheme = st.session_state.get(key)
            if scheme not in (storage.SCHEME_CN, storage.SCHEME_INTL):
                scheme = storage.SCHEME_CN
            payload["color_scheme"] = scheme
        elif key == "set_use_ibkr":
            payload["use_ibkr"] = bool(st.session_state.get(key))
        elif key == "set_use_ibkr_fx":
            payload["use_ibkr_fx"] = bool(st.session_state.get(key))
        elif key == "set_use_longport":
            payload["use_longport"] = bool(st.session_state.get(key))
    source_keys = ("use_ibkr", "use_ibkr_fx", "use_longport")
    try:
        storage.save_settings(payload, storage.SETTINGS_PATH)
    except (DataFileLocked, CorruptDataError, OSError) as e:
        st.error(f"设置保存失败: {e}")
        return
    changed = {k: payload.get(k, old.get(k)) for k in source_keys}
    if any(old.get(k) != changed[k] for k in source_keys):
        # 数据源偏好变化: 清缓存, 下次取数按新链路执行并重新打标来源;
        # 页面缓存 (st.cache_data) 由组合页「重载」或 TTL 兜底
        _clear_source_caches()
    st.toast("设置已保存")


def _save_base() -> None:
    """切换基础货币立即写入 portfolio.json (与原侧栏行为一致)."""
    new_base = st.session_state.get("set_base_currency", "CNY")
    try:
        with storage.edit_portfolio(storage.PORTFOLIO_PATH) as data:
            data["base_currency"] = new_base
    except (DataFileLocked, CorruptDataError, OSError) as e:
        st.error(f"基础货币保存失败: {e}")
        return
    st.toast(f"基础货币已保存为 {new_base}")
