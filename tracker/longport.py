"""长桥 (LongPort) OpenAPI 接入: 可选依赖 longport SDK, 失败自动回退默认数据源.

与 tracker.ibkr 同一套可选增强模式:
  - 行情/历史: orchestration 前置 (settings.json "use_longport": true 启用)
  - 持仓导入: import longport (OAuth 登录后读取账户持仓)

行情附带 PB (calc_indexes PbRatio, 实时撮合口径): 反推每股净资产填入
Quote.book_value, 供 PB 阈值提醒使用 (不依赖 yfinance fundamentals)。
calc_indexes 失败静默跳过 (PB 提醒回落 fundamentals 链路)。

TTM 股息率: ``fetch_dividend_yields`` 走 calc_indexes(DividendRatioTtm),
供自选股息率提醒在 yfinance/东财都拿不到时兜底 (东财快照没有股息率字段)。

认证两种方式 (配置文件 longport.json, 数据目录下; 模板 longport.example.json
随包分发在 tracker/templates/):
  - oauth: OAuthBuilder 浏览器授权, token 由 SDK 持久化在
    ~/.longbridge/openapi/tokens/<client_id> (新 longbridge SDK) 或
    ~/.longport/openapi/tokens/<client_id> (旧 longport SDK), 并自动刷新
  - apikey: 开发者中心 User Center 的 app_key/app_secret/access_token (HMAC 由 SDK 处理)

代码映射 (内部 Yahoo 规范 ↔ 长桥 ticker.region):
  AAPL ↔ AAPL.US / 0700.HK ↔ 700.HK (长桥不补零) / 600519.SS ↔ 600519.SH /
  000001.SZ ↔ 000001.SZ / 830799.BJ ↔ 无 (长桥暂不支持北交所)
"""

from __future__ import annotations

import math
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pandas as pd

from .config import load_json_object, merge_config, resolve_config_path
from .paths import TEMPLATES_DIR, data_home
from .providers.base import Quote
from .symbols import Market, _is_us_preferred, parse, type_for_symbol, valuation_currency
from .symbol_migrations import migrate_symbol
from .util import finite_float as _f
from .util import non_negative_float as _non_negative
from .util import positive_float as _positive
from .util import with_timeout

# 用户真实配置落数据目录 (源码树即仓库根; pip 安装后 ~/.tracker/longport.json);
# 模板随包分发, env LONGPORT_CONFIG 优先于两者
DEFAULT_CONFIG = data_home() / "longport.json"
EXAMPLE_CONFIG = TEMPLATES_DIR / "longport.example.json"

# 兜底: 无任何配置文件时的非敏感默认 (auth=oauth 需用户在 longport.json 填 client_id)
_FALLBACK: dict = {
    "auth": "oauth",
}

# 长桥单次 quote/static 请求上限 500; 保守分批避开边界
_BATCH = 200

#: 单次 SDK 阻塞调用硬超时 (秒). 长桥长连接/重连在 TCP 半开或服务端无响应时
#: 可无限挂起; 不设超时会把整个 warm 周期/页面请求拖死 (曾卡住 >5 小时).
#: 正常 quote/static/历史请求 1-3s 返回; 15s 足够且超时后快速降级下一数据源。
try:
    _RPC_TIMEOUT = max(1.0, float(os.environ.get("TRACKER_LONGPORT_TIMEOUT", "15") or 15))
except ValueError:
    _RPC_TIMEOUT = 15.0
#: close() 也可能卡在死连接上; 清理超时不应反向拖住主流程
_CLOSE_TIMEOUT = 3.0

_UNAVAILABLE_TTL = 60.0
_quote_ctx = None
_unavailable: tuple[str, float] | None = None
_lock = threading.Lock()
# SDK QuoteContext 不保证并发调用安全, 且死连接重建会 close 旧上下文;
# 页面/保温/估值兜底多线程共用一个上下文时串行化请求, 避免一边 close
# 一边使用或重试踩踏。
_call_lock = threading.RLock()


def load_config(path: str | Path | None = None) -> dict:
    """读取长桥配置: 真实文件(或 env/显式 path) 覆盖模板 longport.example.json 覆盖兜底.

    字段: auth (oauth|apikey), client_id (OAuth 客户端), callback_port (OAuth 本地回调端口),
    app_key/app_secret/access_token (apikey), language (en|zh-CN|zh-HK)。
    _comment 开头字段被忽略。真实配置含敏感信息, 已 gitignore。
    """
    target = resolve_config_path(
        path,
        "LONGPORT_CONFIG",
        DEFAULT_CONFIG,
        EXAMPLE_CONFIG,
        require_exists=True,
    )
    return merge_config(
        _FALLBACK,
        load_json_object(EXAMPLE_CONFIG),
        load_json_object(target),
        ignore_prefix="_comment",
    )


def reset() -> None:
    """断开缓存的连接上下文 (配置变更/登录成功后调用, 下次取数重建)."""
    global _unavailable
    with _call_lock:
        _drop_quote_ctx()
        _unavailable = None


# ---------------------------------------------------------------------------
# SDK 可用性 / Config 构造
# ---------------------------------------------------------------------------


_SDK_PACKAGE: str | None = None


def _sdk():
    """优先加载改名后的 longbridge SDK, 旧环境回退 longport.

    两个包共享同一套 OpenAPI 接口, 但 OAuth token 目录不同:
    longbridge -> ~/.longbridge/openapi/tokens, longport -> ~/.longport/openapi/tokens。
    """
    global _SDK_PACKAGE
    try:
        import longbridge.openapi as api

        _SDK_PACKAGE = "longbridge"
    except ImportError:
        try:
            import longport.openapi as api

            _SDK_PACKAGE = "longport"
        except ImportError as e:
            raise RuntimeError(
                "未安装 longbridge/longport (pip install longbridge)"
            ) from e
    # 两个包导出的原生模块都叫 openapi, 仅看 __name__ 无法区分。
    try:
        setattr(api, "__madeleine_sdk_package__", _SDK_PACKAGE)
    except (AttributeError, TypeError):
        pass
    return api


def sdk_package_name() -> str:
    """当前选中 SDK 的发行包名 (longbridge/longport)."""
    api = _sdk()
    return str(
        getattr(api, "__madeleine_sdk_package__", None)
        or _SDK_PACKAGE
        or ("longbridge" if api.__name__.startswith("longbridge") else "longport")
    )


def _language(api, cfg: dict):
    lang = str(cfg.get("language") or "").strip()
    mapping = {
        "zh-CN": api.Language.ZH_CN,
        "zh-HK": api.Language.ZH_HK,
        "en": api.Language.EN,
    }
    return mapping.get(lang)


def _config_kwargs(api, cfg: dict) -> dict:
    """longport.json 的通用 Config 参数 (语言 + 可选端点覆盖).

    OAuth 登录子进程验证凭据时也必须使用同一套端点覆盖, 否则在 .cn 域名
    无法解析的网络里登录会失败而正式取数配置其实是对的。
    """
    kwargs: dict = {}
    lang = _language(api, cfg)
    if lang is not None:
        kwargs["language"] = lang
    # 端点覆盖 (可选): SDK 默认端点随账号区域解析, 部分网络环境 (如 .cn 域名
    # 无法解析) 需显式指定国际端点。http_url/quote_ws_url/trade_ws_url 任一可配。
    for key, kw in (
        ("http_url", "http_url"),
        ("quote_ws_url", "quote_ws_url"),
        ("trade_ws_url", "trade_ws_url"),
    ):
        val = str(cfg.get(key) or "").strip()
        if val:
            kwargs[kw] = val
    return kwargs


def build_config(cfg: dict | None = None):
    """longport.json → SDK Config; 认证方式与凭据错误在此显式报错."""
    api = _sdk()
    cfg = cfg or load_config()
    kwargs = _config_kwargs(api, cfg)
    auth = str(cfg.get("auth") or "oauth").strip().lower()
    if auth == "apikey":
        app_key = str(cfg.get("app_key") or "").strip()
        app_secret = str(cfg.get("app_secret") or "").strip()
        access_token = str(cfg.get("access_token") or "").strip()
        if not (app_key and app_secret and access_token):
            raise RuntimeError(
                "longport.json 缺少 app_key/app_secret/access_token"
                " (auth=apikey 需开发者中心 User Center 的应用凭据)"
            )
        return api.Config.from_apikey(app_key, app_secret, access_token, **kwargs)
    if auth != "oauth":
        raise RuntimeError(f"未知认证方式: {auth!r} (可选: oauth/apikey)")
    client_id = str(cfg.get("client_id") or "").strip()
    if not client_id:
        raise RuntimeError(
            "longport.json 缺少 client_id — 请在开发者中心完成 OAuth 客户端注册"
            "后填入 (文档: https://open.longportapp.com/docs/how-to-access-api)"
        )
    if "填入" in client_id or "YOUR_" in client_id:
        # 模板占位值: 直接报配置错误, 绝不发起授权流 (OAuth 会阻塞等浏览器回调)
        raise RuntimeError(
            "longport.json 的 client_id 仍是模板占位值, 请填入真实 client_id"
        )
    if not oauth_token_cached(client_id):
        # 取数路径 (页面/CLI/保温线程) 不能触发阻塞式 OAuth: SDK build()
        # 会等浏览器回调并持有 GIL, 在没有 token 的机器上会把整个服务挂死。
        # 首次授权必须走独立子进程 (tracker longport-login / 设置页登录)。
        raise RuntimeError(
            "长桥尚未登录 (未找到本地 token); 请先运行 "
            "`tracker longport-login` 或在设置页完成 OAuth 授权"
        )
    oauth = oauth_login(cfg)
    return api.Config.from_oauth(oauth, **kwargs)


def _oauth_token_path(client_id: str) -> Path:
    """当前选中 SDK 的 token 路径 (longbridge / longport 各用各的目录)."""
    cid = str(client_id or "").strip()
    root = Path.home()
    if sdk_package_name() == "longbridge":
        return root / ".longbridge" / "openapi" / "tokens" / cid
    return root / ".longport" / "openapi" / "tokens" / cid


def oauth_token_cached(client_id: str) -> bool:
    """当前 SDK 是否已有该 client_id 的本地 token 缓存 (OAuth 已授权)."""
    cid = str(client_id or "").strip()
    if not cid:
        return False
    return _oauth_token_path(cid).exists()


def oauth_login(cfg: dict | None = None, on_open_url=None):
    """OAuth 登录: token 已缓存则直接复用 (不弹浏览器), 否则启动授权流并阻塞.

    token 由当前 SDK 缓存到自己的目录并自动刷新; 不复用另一套 SDK 的 token。
    on_open_url: 可选回调 (url), 替代默认打印行为 (CLI --json 用它截获 URL)。
    """
    api = _sdk()
    cfg = cfg or load_config()
    client_id = str(cfg.get("client_id") or "").strip()
    if not client_id or "填入" in client_id or "YOUR_" in client_id:
        raise RuntimeError("longport.json 缺少有效 client_id, 无法发起 OAuth 授权")
    port = cfg.get("callback_port")
    builder = (
        api.OAuthBuilder(client_id, int(port)) if port else api.OAuthBuilder(client_id)
    )
    return builder.build(on_open_url or _print_auth_url)


def _print_auth_url(url: str) -> None:
    print(f"请在浏览器中打开以下链接完成长桥授权:\n  {url}")


# ---------------------------------------------------------------------------
# 代码映射: 内部 Yahoo 规范 ↔ 长桥 ticker.region
# ---------------------------------------------------------------------------


def yahoo_to_longport(yahoo: str) -> str | None:
    """内部规范代码 → 长桥 ticker.region; 长桥不支持的市场返回 None.

    AAPL → AAPL.US; 0700.HK → 700.HK (长桥不补零); 600519.SS → 600519.SH;
    000001.SZ 原样; D05.SI → D05.SG; 美股类别/优先股 TAP-A → TAP.A.US,
    WFC-PL → WFC.PR.L.US; 其它后缀 (.DE/.L/.TO/.AX/.T/.KS/.KQ/.BJ...) 不支持。
    """
    s = str(yahoo).strip().upper()
    head, dot, suffix = s.rpartition(".")
    if not dot:
        # 美股类别股/优先股: Yahoo 连字符 → 长桥点分 (TAP-A → TAP.A.US,
        # WFC-PL → WFC.PR.L.US); 纯字母数字裸代码 (AAPL) 原样 + .US
        base, hyphen, tail = s.partition("-")
        if hyphen and tail:
            # 长桥 ticker 必须带 region 后缀: TAP.A.US / WFC.PR.L.US
            if _is_us_preferred(tail):
                return f"{base}.PR.{tail[1:]}.US"
            return f"{base}.{tail}.US"
        return f"{s}.US"
    if suffix == "HK":
        return f"{head.lstrip('0') or '0'}.HK"
    if suffix == "SS":
        return f"{head}.SH"
    if suffix == "SZ":
        return f"{head}.SZ"
    if suffix == "SI":
        return f"{head}.SG"
    return None


def longport_to_yahoo(symbol: str) -> str | None:
    """长桥 ticker.region → 内部规范代码; 未知形态返回 None.

    700.HK → 0700.HK (4位补零); 600519.SH → 600519.SS; AAPL.US → AAPL;
    G13.SG → G13.SI; 美股类别股/优先股: TAP.A.US → TAP-A, WFC.PR.L.US 形态
    (Yahoo 惯例: 类别股连字符+单字母, 优先股连字符+P+系列字母)。
    """
    raw = str(symbol).strip().upper()
    if "." not in raw:
        return None
    head, _, region = raw.rpartition(".")
    if region == "HK":
        return f"{head.lstrip('0') or '0'}".zfill(4) + ".HK"
    if region == "SH":
        return f"{head}.SS"
    if region == "SZ":
        return f"{head}.SZ"
    if region == "US":
        # 类别股/优先股: 长桥点分限定 (TAP.A / WFC.PR.L) → Yahoo 连字符惯例
        # (类别股 X-A; 优先股 X-P + 系列字母, 如 WFC-PL)
        parts = head.split(".")
        if len(parts) >= 2:
            base = parts[0]
            qual = parts[1:]
            # PR (preferred) 系列: X.PR.L → X-PL; 类别: X.A → X-A
            if qual[0] == "PR":
                return base + "-P" + "".join(qual[1:])
            return base + "-" + "".join(qual)
        return head
    if region == "SG":
        return f"{head}.SI"  # SGX: Yahoo 规范后缀 .SI (yfinance 无 .SG 数据)
    return None


def _is_unquoted_placeholder(symbol: str) -> bool:
    """长桥未挂牌/未定价占位代码 (打新股 N 前缀等): 拿不到行情, 导入即死代码.

    长桥对未挂牌新股用 N 前缀 ticker (如 N22117.HK); 挂牌后恢复原代码。
    纯数字打头 N + 后缀形态仅占位符使用, 正常上市证券没有这种代码。
    """
    head, _, region = str(symbol).strip().upper().rpartition(".")
    return (
        bool(head)
        and region in ("HK", "US")
        and head.startswith("N")
        and head[1:].isdigit()
    )


# ---------------------------------------------------------------------------
# 连接管理 (QuoteContext 长连接缓存; 失败 TTL 防抖)
# ---------------------------------------------------------------------------


def _close_ctx(ctx) -> None:
    """尽力关闭 SDK 连接上下文 (旧版本无 close 时静默跳过)."""
    close = getattr(ctx, "close", None)
    if callable(close):
        try:
            with_timeout(close, _CLOSE_TIMEOUT)
        except Exception:  # noqa: BLE001 - 清理失败/超时不掩盖上层错误
            pass


def _drop_quote_ctx() -> None:
    """丢弃缓存的 QuoteContext (疑似死连接): 下次取数重建新连接。"""
    global _quote_ctx
    with _lock:
        old, _quote_ctx = _quote_ctx, None
    _close_ctx(old)


def _note_rpc_timeout() -> None:
    """记录 RPC 超时冷却: 后续调用 TTL 内快速降级, 不再制造阻塞线程."""
    global _unavailable
    with _lock:
        _unavailable = (f"RPC 超时 (>{_RPC_TIMEOUT:g}s)", time.time())


def _ctx_call(fn, *args, cfg: dict | None = None, **kwargs):
    """带死连接重连的 ctx 调用: 每次阻塞调用硬超时; 非超时异常重建一次再试.

    长连接被服务端/网络断开后, SDK 的 QuoteContext 不暴露 isConnected(),
    死连接上再调用只会持续报错 —— 必须在调用层重建。但 SDK 调用可能卡在
    TCP 半开/服务端无响应 (无超时), 因此每次调用放在守护线程中限时等待;
    超时后丢弃连接并进入短冷却, 由上层立即降级其它数据源。
    """
    with _call_lock:
        ctx = _get_quote_ctx(cfg)
        if ctx is None:
            raise RuntimeError(unavailable_reason() or "长桥连接不可用")
        try:
            return with_timeout(fn, _RPC_TIMEOUT, ctx, *args, **kwargs)
        except TimeoutError:
            _drop_quote_ctx()
            _note_rpc_timeout()
            raise
        except Exception:
            _drop_quote_ctx()
            ctx = _get_quote_ctx(cfg)
            if ctx is None:
                raise
            try:
                return with_timeout(fn, _RPC_TIMEOUT, ctx, *args, **kwargs)
            except TimeoutError:
                _drop_quote_ctx()
                _note_rpc_timeout()
                raise


def _get_quote_ctx(cfg: dict | None = None):
    global _quote_ctx, _unavailable
    with _lock:
        if _quote_ctx is not None:
            return _quote_ctx
        if _unavailable is not None:
            if time.time() - _unavailable[1] < _UNAVAILABLE_TTL:
                return None
            _unavailable = None
        try:
            api = _sdk()
            ctx = with_timeout(
                lambda: api.QuoteContext(build_config(cfg)), _RPC_TIMEOUT
            )
            _quote_ctx = ctx
            return ctx
        except Exception as e:  # noqa: BLE001 - 可选增强: 失败降级并 TTL 防抖
            if isinstance(e, TimeoutError):
                reason = f"连接超时 (>{_RPC_TIMEOUT:g}s)"
            else:
                reason = f"{type(e).__name__}: {e}"
            _unavailable = (reason[:200], time.time())
            return None


def has_context() -> bool:
    """当前进程是否已有可用的 QuoteContext (行情链路刚用过长桥).

    供 TTM 股息率兜底判断 ``use_longport`` 开关之外的「本次命令已连上长桥」
    场景; 不建立新连接。
    """
    with _lock:
        return _quote_ctx is not None


def unavailable_reason() -> str | None:
    """最近一次连接失败原因 (TTL 内); 供调用方输出提示."""
    if _unavailable is not None and time.time() - _unavailable[1] < _UNAVAILABLE_TTL:
        return _unavailable[0]
    return None


# ---------------------------------------------------------------------------
# 行情 / 历史
# ---------------------------------------------------------------------------


def _currency_for(yahoo: str) -> str:
    # 长桥 SecurityQuote 不带币种字段, parse() 对 .HK 只知市场默认 HKD, 这里按代码
    # 形态纠正 (权威币种以 static_info.currency 为准, 见 get_quotes_longport):
    #   · 人民币柜台 8 开头 5 位 (82318.HK 中国平安-R) → CNY;
    #   · 美元柜台 (09xxx/41xxx, 仅 ETF 三柜台) 剥前导零后与港币主板代码同形
    #     (9070.HK 是美元柜台, 9988.HK 是阿里, 9888.HK 是百度, 9834.HK 是安硕
    #     纳指一百-U), 无法按形态推导 → 只能落市场默认 HKD, 等 static_info /
    #     IBKR contract.currency / yfinance 按码自报 (Yahoo: 9188.HK=USD,
    #     3188.HK=HKD, 83188.HK=CNY)。
    # 形态规则统一收口在 symbols.parse (与 type_for_symbol 同原则: 同一代码在任何
    # 路径下只有一个判定), 此处不再重复正则 —— 早先重复的 `^9\d{4}\.HK$` 号段在港股
    # 不存在, 从未命中过; 放松成 `^9\d{3}` 则会把阿里/百度误判成 USD (~7.8 倍错误)。
    try:
        return parse(yahoo).currency
    except ValueError:
        return "USD"


def can_access(p) -> bool:
    """长桥是否覆盖该代码 (行情/历史共用同一套域过滤).

    crypto/index 无长桥合约; B 股/SG 无长桥柜台; 沪深可转债长桥也没有行情
    与日K。混进批次会让长桥对非法代码整批报错, 拖丢同批其它代码。
    """
    if p.type in ("crypto", "index") or p.is_b_share or p.market is Market.SG:
        return False
    if p.is_cn_convertible_bond:
        return False
    return yahoo_to_longport(p.yahoo) is not None


def get_quotes_longport(
    parsed: list, cfg: dict | None = None
) -> tuple[dict[str, Quote], str | None]:
    """批量实时行情 (QuoteContext.quote): 返回 {yahoo: Quote}, 不可用返回 ({}, reason).

    只认领长桥支持的市场 (美股/港股/沪深); 其它市场交回默认数据源。
    附带 calc_indexes 反推每股净资产/总市值; 拉取失败不影响行情本体。
    """
    mappable = [
        (p, yahoo_to_longport(p.yahoo))
        for p in parsed
        # crypto/index/B股/SG/可转债的过滤收口在 can_access; 伪 ticker 或
        # 无行情的代码混入同批会让长桥整批报错, 拖丢同批所有股票行情。
        if can_access(p)
    ]
    if not mappable:
        return {}, None
    quotes: dict[str, Quote] = {}
    reason = None
    for i in range(0, len(mappable), _BATCH):
        chunk = mappable[i : i + _BATCH]
        try:
            resp = _ctx_call(
                lambda c, syms: c.quote(syms),
                [lp for _, lp in chunk],
                cfg=cfg,
            )
        except Exception as e:  # noqa: BLE001 - 整批失败降级默认源
            reason = f"{type(e).__name__}: {e}"[:200]
            break
        by_lp = {str(getattr(sq, "symbol", "") or "").strip(): sq for sq in resp}
        pb_ratios = _pb_ratios_longport([lp for _, lp in chunk], cfg=cfg)
        mcap_by_lp = _total_market_values_longport([lp for _, lp in chunk], cfg=cfg)
        names_by_lp, ccy_by_lp = static_names_longport(
            [lp for _, lp in chunk], cfg=cfg
        )
        for p, lp in chunk:
            sq = by_lp.get(lp)
            if sq is None:
                continue
            price = _f(getattr(sq, "last_done", None))
            prev = _f(getattr(sq, "prev_close", None))
            # 停牌/无成交 last_done 可能为 0: 产出 price=0 会让快照市值归零并触发
            # 所有下限阈值误报。与 IBKR quote_from_ticker 一致地拒绝 ≤0 (回落默认源)
            if price is None or price <= 0:
                continue
            chg = (price - prev) / prev * 100.0 if prev else None
            pb = pb_ratios.get(lp)
            # 长桥对人民币柜台/沪深港通报 CNH (离岸人民币), 与项目 CNY 口径
            # 统一 (同 IBKR quote_from_ticker); 否则汇率层只认 CNY, 整行缺失。
            ccy = str(ccy_by_lp.get(lp) or _currency_for(p.yahoo) or "").upper()
            if ccy == "CNH":
                ccy = "CNY"
            quotes[p.yahoo] = Quote(
                symbol=p.yahoo,
                name=names_by_lp.get(lp),
                price=price,
                prev_close=prev,
                change_pct=chg,
                currency=ccy,
                # 长桥实时撮合口径 PB → 反推 BVPS (实测与 yfinance 口径一致)
                book_value=price / pb if pb is not None and pb > 0 else None,
                market_cap=mcap_by_lp.get(lp),
                source="longport",
            )
    return quotes, reason


def _calc_index_longport(
    symbols_lp: list[str],
    index_name: str,
    attr: str,
    cfg: dict | None = None,
    *,
    allow_zero: bool = False,
) -> dict[str, float | None]:
    """calc_indexes(单项指标) → {lp_symbol: 数值}; 失败/空输入返回 {}.

    PB / 总市值 / TTM 股息率等可选增强共用: 任何异常静默吞掉 (行情本体已到手,
    不为基本面拖垮取数)。默认只保留有限正数; 股息率允许 0 (不分红是有效值),
    由 ``allow_zero=True`` 开启。
    """
    if not symbols_lp:
        return {}
    try:
        index = getattr(_sdk().CalcIndex, index_name)
        resp = _ctx_call(
            lambda c, syms: c.calc_indexes(syms, [index]),
            list(symbols_lp),
            cfg=cfg,
        )
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, float | None] = {}
    for r in resp or []:
        sym = str(getattr(r, "symbol", "") or "").strip()
        if not sym:
            continue
        try:
            value = float(getattr(r, attr, None))
        except (TypeError, ValueError):
            value = None
        out[sym] = _non_negative(value) if allow_zero else _positive(value)
    return out


def _pb_ratios_longport(
    symbols_lp: list[str], cfg: dict | None = None
) -> dict[str, float | None]:
    """calc_indexes(PbRatio) → {lp_symbol: PB 倍数}; 失败/空输入返回 {}."""
    return _calc_index_longport(symbols_lp, "PbRatio", "pb_ratio", cfg)


def _total_market_values_longport(
    symbols_lp: list[str], cfg: dict | None = None
) -> dict[str, float | None]:
    """calc_indexes(TotalMarketValue) → {lp_symbol: 总市值 (当地货币)}; 失败返回 {}."""
    return _calc_index_longport(
        symbols_lp, "TotalMarketValue", "total_market_value", cfg
    )


def fetch_dividend_yields(
    symbols: list[str], cfg: dict | None = None
) -> dict[str, float | None]:
    """批量取长桥 TTM 股息率 (百分数) → {yahoo: pct | None}.

    使用 ``CalcIndex.DividendRatioTtm`` (``dividend_ratio_ttm``)。只返回长桥
    覆盖且 ``calc_indexes`` 请求成功的代码 (美股/港股/沪深; B股/SG/加密/指数
    不返回)。0 是有效值 (不分红); None 表示长桥成功响应但该标的无数据,
    调用方可继续回落其它源。请求失败/未登录时不返回任何代码, 避免把临时故障
    当成「确认无股息」缓存。
    """
    mappable: list[tuple[str, str]] = []
    for raw in dict.fromkeys(str(s).strip() for s in symbols):
        if not raw:
            continue
        try:
            p = parse(raw)
        except ValueError:
            continue
        # 与 get_quotes_longport 相同的域过滤: 这些市场长桥没有/不适合取指标
        if not can_access(p):
            continue
        lp = yahoo_to_longport(p.yahoo)
        if lp:
            mappable.append((p.yahoo, lp))
    if not mappable:
        return {}

    out: dict[str, float | None] = {}
    for i in range(0, len(mappable), _BATCH):
        chunk = mappable[i : i + _BATCH]
        values = _calc_index_longport(
            [lp for _, lp in chunk],
            "DividendRatioTtm",
            "dividend_ratio_ttm",
            cfg,
            allow_zero=True,
        )
        if not values:
            # 整块失败 (未登录/限流/网络): 不缓存, 让调用方回落其它源
            continue
        for sym, lp in chunk:
            if lp in values:
                out[sym] = values[lp]
    return out


def static_names_longport(
    symbols_lp: list[str], cfg: dict | None = None
) -> tuple[dict[str, str], dict[str, str]]:
    """长桥代码 → (名称 dict, 币种 dict) (static_info); 失败返回 ({}, {}).

    名称与币种均为可选增强, 缺失不影响行情本体。币种取自
    SecurityStaticInfo.currency —— 港股多柜台 RMB(8 开头 5 位)/USD(09xxx/41xxx,
    ETF 专属) 计价的权威来源, 比 _currency_for 按代码形态猜可靠 (美元柜台剥前导
    零后与港币主板代码同形, 猜错会致 ~7.8 倍错误, 详见 _currency_for 注释)。
    """
    if not symbols_lp:
        return {}, {}
    names: dict[str, str] = {}
    currencies: dict[str, str] = {}
    for i in range(0, len(symbols_lp), _BATCH):
        chunk = symbols_lp[i : i + _BATCH]
        try:
            for info in _ctx_call(lambda c, syms: c.static_info(syms), chunk, cfg=cfg):
                lp = str(getattr(info, "symbol", "") or "").strip()
                name = (
                    str(getattr(info, "name_cn", "") or "").strip()
                    or str(getattr(info, "name_en", "") or "").strip()
                    or str(getattr(info, "name_hk", "") or "").strip()
                )
                ccy = str(getattr(info, "currency", "") or "").strip().upper()
                if lp:
                    if name:
                        names[lp] = name
                    if ccy:
                        currencies[lp] = ccy
        except Exception:  # noqa: BLE001 - 名称/币种缺失不阻塞行情
            # 单块失败 (限流/死连接) 只丢该块的名称/币种, 后续块继续:
            # break 会让后面所有块都退回按代码形态猜币种 (港股多柜台会猜错)
            continue
    return names, currencies


_MARKET_TZ = {
    Market.US: "America/New_York",
    Market.HK: "Asia/Hong_Kong",
    Market.CN: "Asia/Shanghai",
    Market.BJ: "Asia/Shanghai",
}


def _market_date(value, market: Market) -> date | None:
    """K线时间戳 → 交易所所在时区的日期.

    SDK 的 ``Candlestick.timestamp`` 由 Rust 侧
    ``PyDateTime::from_timestamp(..., None)`` 生成: 它是**进程本地时区**的
    naive datetime。Docker 默认 UTC 下, 港股 00:00 会被表示成前一天
    16:00 UTC, 直接 ``.date()`` 会让整段历史提前一天。这里先还原为绝对
    时刻 (naive 按系统本地时区解释), 再换算到交易所时区取日期。
    """
    tz_name = _MARKET_TZ.get(market)
    try:
        tz = ZoneInfo(tz_name) if tz_name else None
    except (ZoneInfoNotFoundError, ValueError):
        tz = None

    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            # 与 SDK 的 from_timestamp(..., None) 对偶: naive 即系统本地墙上时间
            dt = dt.astimezone()
        if tz is None:
            return dt.date()
        return dt.astimezone(tz).date()

    if isinstance(value, (int, float)) and math.isfinite(value):
        # 数字按 Unix 秒处理 (长桥文档口径), 而非 pandas 默认的纳秒
        dt = datetime.fromtimestamp(value, tz=timezone.utc)
        return dt.astimezone(tz).date() if tz else dt.date()

    try:
        ts = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(ts):
        return None
    if ts.tzinfo is not None:
        return ts.tz_convert(tz).date() if tz else ts.date()
    return ts.date()


def get_history_longport(
    p, start_date: str, end_date: str | None = None, cfg: dict | None = None
) -> pd.DataFrame | None:
    """历史日线 (history_candlesticks_by_date); 不可用/不支持返回 None (调用方回退).

    前复权 (ForwardAdjust) 与 yfinance 口径一致; 输出 date/open/high/low/close/volume 升序。
    """
    # 与 get_quotes_longport 相同的域过滤: crypto/index/B 股/SG/可转债没有
    # 长桥历史柜台, 伪 ticker 只会浪费配额并把死连接重连一次 (最终仍回退)。
    if not can_access(p):
        return None
    lp = yahoo_to_longport(p.yahoo)
    if lp is None:
        return None
    api = _sdk()
    end = date.fromisoformat(end_date) if end_date else date.today()
    start = date.fromisoformat(start_date)
    # 长桥 history_candlesticks_by_date 单次最多返回 1000 根, 超过时只给
    # 靠近 end 的一段 (见官方文档)。60 个月 ≈1250 个交易日, 不翻页会静默
    # 丢掉最早约一年的数据; 且本函数直接返回非 None 结果, 上游不会再回退
    # yfinance 补齐。按「取回的第一根日期 - 1 天」向前翻页直到覆盖 start。
    rows: list[dict] = []
    seen_dates: set[date] = set()
    cursor_end = end
    partial = False
    while True:
        try:
            candles = _ctx_call(
                lambda c, e=cursor_end: c.history_candlesticks_by_date(
                    lp, api.Period.Day, api.AdjustType.ForwardAdjust, start, e
                ),
                cfg=cfg,
            )
        except Exception:  # noqa: BLE001 - 历史数据不可用即回退默认源
            # 已经翻过页时保留已取到的部分, 不让一次远端失败丢掉整段历史;
            # 但必须标记 partial, 让上层不要按完整 months 窗口写磁盘缓存
            # (否则接下来 30 分钟都会缺少更早的数据)。
            if not rows:
                return None
            partial = True
            break
        if not candles:
            break
        page_dates: list[date] = []
        for c in candles:
            d = _market_date(getattr(c, "timestamp", None), p.market)
            if d is None:
                continue
            page_dates.append(d)
            if d in seen_dates:
                continue
            seen_dates.add(d)
            rows.append(
                {
                    # date 对象 (非 isoformat 字符串): 与 IBKR 路径同构, 兼容
                    # cli/history 的 %Y-%m-%d 格式化、charting.clean_ohlc 的
                    # to_datetime 与 astype(str); 字符串会让 history 子命令崩
                    "date": d,
                    "open": _f(getattr(c, "open", None)),
                    "high": _f(getattr(c, "high", None)),
                    "low": _f(getattr(c, "low", None)),
                    "close": _f(getattr(c, "close", None)),
                    "volume": int(getattr(c, "volume", 0) or 0),
                }
            )
        if not page_dates:
            break
        first = min(page_dates)
        # 未达单次上限说明已经到 start; 再往前没有数据可翻
        if len(candles) < 1000 or first <= start:
            break
        next_end = first - timedelta(days=1)
        if next_end >= cursor_end:  # 防御: 游标不前进时收尾, 避免死循环
            break
        cursor_end = next_end
    df = pd.DataFrame(rows)
    if df.empty:
        return None
    out = df.sort_values("date").reset_index(drop=True)
    if partial:
        # pandas attrs 会随 get_history 原样传回 prices.get_ohlc; 用它阻止
        # 「截断的历史」按完整窗口落库, 而不是让缓存把缺口固化 30 分钟。
        out.attrs["partial"] = True
    return out


# ---------------------------------------------------------------------------
# 持仓导入 (TradeContext.stock_positions)
# ---------------------------------------------------------------------------


def _us_overview_positions(overview) -> list:
    """USAssetOverview.stock_list → 与 StockPosition 同形的持仓列表.

    美股数据中心账户调用 AP 专用的 stock_positions 会报区域错误, SDK 文档
    指明改用 us_asset_overview().stock_list。字段:
    full_symbol (AAPL.US) / quantity (str) / average_cost (str) / currency.
    """
    out: list = []
    for entry in getattr(overview, "stock_list", None) or []:
        raw = str(
            getattr(entry, "full_symbol", "")
            or getattr(entry, "symbol", "")
            or ""
        ).strip()
        if raw and "." not in raw:
            raw = f"{raw}.US"
        qty = _f(getattr(entry, "quantity", None))
        side = str(getattr(entry, "position_side", "") or "").strip().upper()
        if qty is not None and side == "SHORT" and qty > 0:
            qty = -qty
        out.append(
            SimpleNamespace(
                symbol=raw,
                quantity=qty,
                cost_price=getattr(entry, "average_cost", None),
                currency=getattr(entry, "currency", ""),
            )
        )
    return out


def fetch_stock_positions(cfg: dict | None = None) -> list:
    """读取账户股票持仓 (需要凭据有效); 失败抛 RuntimeError."""
    api = _sdk()
    ctx = None
    try:
        ctx = with_timeout(
            lambda: api.TradeContext(build_config(cfg)), _RPC_TIMEOUT
        )
        try:
            resp = with_timeout(ctx.stock_positions, _RPC_TIMEOUT)
        except Exception as primary:
            # 美股数据中心账户: stock_positions 是 AP 专用接口会报区域错误,
            # 回退 us_asset_overview().stock_list (旧 SDK 无此方法则保留原错).
            overview_fn = getattr(ctx, "us_asset_overview", None)
            if not callable(overview_fn):
                raise
            try:
                overview = with_timeout(overview_fn, _RPC_TIMEOUT)
            except Exception:
                raise primary
            return _us_overview_positions(overview)
        positions: list = []
        for ch in getattr(resp, "channels", []) or []:
            positions.extend(getattr(ch, "positions", []) or [])
        return positions
    except Exception as e:  # noqa: BLE001 - 统一转可读错误
        raise RuntimeError(f"长桥持仓查询失败: {e}") from e
    finally:
        _close_ctx(ctx)


def positions_to_rows(positions: list) -> tuple[list[dict], list[str]]:
    """SDK StockPosition 列表 → 导入 rows (零数量跳过, 无法映射跳过).

    空头 (quantity<0) 保留负数量入账 (与 IBKR 口径一致, analytics 按
    abs(成本) 算收益率), 不再静默丢弃; 数量为 0 的条目跳过并记 skipped。
    avg_cost=0 是合法成本 (赠股/并股), 保留 0 不当缺失。
    """
    rows: list[dict] = []
    skipped: list[str] = []
    for pos in positions:
        raw = str(getattr(pos, "symbol", "") or "").strip()
        # 未挂牌占位代码 (打新中签 N 前缀): 与 watchlist_to_rows 同口径过滤,
        # 否则导入即死码, 每轮快照报「行情缺失」且 append 合并反复带回来
        if _is_unquoted_placeholder(raw):
            skipped.append(f"{raw}: 未挂牌/未定价占位代码, 已跳过")
            continue
        y_mapped = longport_to_yahoo(raw)
        if not y_mapped:
            skipped.append(f"{raw} 无法映射为内部代码 (市场不支持)")
            continue
        # 退市/改码自动迁移到接替码 (无接替码则跳过), 与 watchlist_to_rows 口径
        # 一致: 否则死码会被写进 portfolio.json 并被 append 合并反复带回
        y, mig = migrate_symbol(y_mapped)
        if mig and y == y_mapped:
            skipped.append(f"{raw} 已退市: {mig}")
            continue
        cost_currency_changed = False
        new_ccy = None
        if mig:
            try:
                old_ccy = parse(y_mapped).currency
                new_ccy = parse(y).currency
            except ValueError:
                old_ccy = new_ccy = ""
            if old_ccy.upper() != new_ccy.upper():
                cost_currency_changed = True
                skipped.append(
                    f"{raw} → {y} ({mig}) 为跨币种迁移 ({old_ccy}→{new_ccy}), "
                    "原账户成本不适用: 请手工核对成本/数量"
                )
            else:
                skipped.append(f"{raw} → {y} ({mig})")
        qty = _f(getattr(pos, "quantity", None))
        if qty is None or qty == 0:
            # 0 数量与非法数量都要记 skipped: 否则零仓位条目从导入报告里
            # 无声消失, 用户无法区分「成功跳过」与「静默丢弃」
            skipped.append(
                f"{raw}: 数量缺失或非法, 已跳过"
                if qty is None
                else f"{raw}: 数量为 0, 已跳过"
            )
            continue
        cost = None if cost_currency_changed else _f(getattr(pos, "cost_price", None))
        ccy = str(getattr(pos, "currency", "") or "").strip().upper()
        # 长桥对沪深/人民币柜台报 CNH, 与行情路径统一归成项目 CNY 口径.
        if ccy == "CNH":
            ccy = "CNY"
        if cost_currency_changed and new_ccy:
            ccy = valuation_currency(new_ccy)
        rows.append(
            {
                "symbol": y,
                "type": type_for_symbol(y),
                "quantity": round(qty, 6),
                "avg_cost": round(cost, 6) if cost is not None else None,
                "currency": ccy or None,
            }
        )
    return rows, skipped


# ---------------------------------------------------------------------------
# 自选导入 (QuoteContext.watchlist)
# ---------------------------------------------------------------------------


def fetch_watchlist_groups(cfg: dict | None = None) -> list:
    """读取账户自选分组 (WatchlistGroup 列表); 失败抛 RuntimeError."""
    try:
        return _ctx_call(lambda c: c.watchlist(), cfg=cfg) or []
    except Exception as e:  # noqa: BLE001 - 统一转可读错误
        raise RuntimeError(f"长桥自选查询失败: {e}") from e


def watchlist_to_rows(groups: list) -> tuple[list[dict], list[str]]:
    """WatchlistGroup 列表 → watchlist.json 条目 rows + skipped 原因.

    归一: 长桥 ticker.region → Yahoo 规范代码 (700.HK→0700.HK, 600519.SH→
    600519.SS, G13.SG→G13.SI, AAPL.US→AAPL); 每组一个 list 名, 同代码多组
    的 lists 并集由 save_watchlist 去重合并。无法映射/解析失败默认跳过
    (记入 skipped, 不静默丢弃); watchlist.json 对垃圾代码容忍度低。
    长桥占位代码 (N 前缀打新) 与已退市无接替码的代码同样跳过;
    改码代码自动迁移到接替代码 (symbol_migrations)。
    """
    from .symbols import parse

    rows: list[dict] = []
    skipped: list[str] = []
    seen: set[str] = set()
    for g in groups:
        name = str(getattr(g, "name", "") or "").strip() or "长桥自选"
        for sec in getattr(g, "securities", []) or []:
            raw = str(getattr(sec, "symbol", "") or "").strip()
            if not raw:
                continue
            if _is_unquoted_placeholder(raw):
                msg = f"{raw} 未挂牌/未定价 (长桥占位代码), 已跳过"
                if msg not in skipped:
                    skipped.append(msg)
                continue
            raw_mapped = longport_to_yahoo(raw)
            if not raw_mapped:
                msg = f"{raw} 无法映射为内部代码 (市场不支持)"
            else:
                # 退市/改码代码自动迁移到接替代码 (无接替码则跳过)
                yahoo, mig = migrate_symbol(raw_mapped)
                if mig and yahoo == raw_mapped:
                    msg = f"{raw} 已退市: {mig}"
                    if msg not in skipped:
                        skipped.append(msg)
                    continue
                try:
                    yahoo = parse(yahoo).yahoo
                except ValueError as e:
                    msg = f"{raw}: {e}"
                else:
                    msg = None
            if msg:
                # 同一代码在多个分组重复出现: 跳过原因只记一次
                if msg not in skipped:
                    skipped.append(msg)
                continue
            note = str(getattr(sec, "name", "") or "").strip()
            wp = _f(getattr(sec, "watched_price", None))
            if wp:
                # 关注价 (当地货币, 长桥 App 里的成本锚): watchlist.json schema 无此键,
                # 并入 note 供参考, 阈值留给用户自己设
                ref = f"长桥关注价 {wp:g}"
                note = f"{note} ({ref})" if note else ref
            if yahoo in seen:
                # 同代码已在先前分组导入过: 补组名; 首条无 note(空名称/无关注价)
                # 而后续分组带了名称时补上, 不把可见信息丢掉。
                for r in rows:
                    if r["symbol"] != yahoo:
                        continue
                    if name not in r["lists"]:
                        r["lists"].append(name)
                    if note and not r.get("note"):
                        r["note"] = note
                    break
                continue
            seen.add(yahoo)
            rows.append({"symbol": yahoo, "lists": [name], "note": note or None})
    return rows, skipped
