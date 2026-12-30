"""IBKR Gateway 行情接入: ib_async/ib_insync 可选依赖, 失败自动回退.

配置从配置文件读取, 不在代码中写死:
  优先 ibkr.json (数据目录下的真实配置, 已被 gitignore, 可含敏感信息)
  其次 ibkr.example.json (包内模板 tracker/templates/, 兜底保证开箱即用)
  亦可环境变量 IBKR_CONFIG 显式指定路径。
  数据目录 = TRACKER_HOME > 源码树仓库根 > 平台用户目录 (见 tracker/paths.py);
  pip 安装后首次使用 `tracker init` 可把模板复制到数据目录再改。

Gateway 模式: "mode" 字段 paper(模拟, 4002) / live(实盘, 4001),
env IBKR_MODE > 文件 mode > 默认 paper; 文件里显式 "port" 优先于模式端口。

TTM 股息率: ``fetch_dividend_yields`` 走 generic tick 456
(``ticker.dividends.past12Months ÷ 现价``), 供 Yahoo/东财/长桥都拿不到时兜底;
需要本机 Gateway 与对应行情订阅, 失败自动跳过。
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from datetime import date, datetime, timedelta
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from . import ibkr_client_ids
from .config import load_json_object, merge_config, resolve_config_path
from .paths import TEMPLATES_DIR, data_home
from .providers.base import Quote
from .symbols import (
    Market,
    ParsedSymbol,
    is_pence,
    parse as _parse_symbol,
    type_for_symbol,
)
from .symbol_migrations import migrate_symbol
from .util import finite_float as _f

# 用户真实配置落数据目录 (源码树即仓库根; pip 安装后 ~/.tracker/ibkr.json);
# 模板随包分发, env IBKR_CONFIG 优先于两者
DEFAULT_CONFIG = data_home() / "ibkr.json"
EXAMPLE_CONFIG = TEMPLATES_DIR / "ibkr.example.json"

logger = logging.getLogger(__name__)

# 兜底: 无任何配置文件时的最小非敏感连接默认 (IB Gateway 本机默认, 非凭据)
_FALLBACK: dict = {
    "host": "127.0.0.1",
    "mode": "paper",
    "client_id": 17,
    "market_data_type": 3,
    "connect_timeout": 4,
    "exchanges": {},
    # 未订阅行情的交易所代号 (如 TSE/VENTURE/LSEIOB1/IBIS): 命中的代码
    # 不交给 IBKR 取行情/K线/股息率, 直接走后续数据源, 避免每轮报未订阅错误。
    "skip_exchanges": [],
}

# IB Gateway API 端口: 模拟盘 / 实盘
_MODE_PORTS = {"paper": 4002, "live": 4001}


def _mode_port(cfg: dict) -> int:
    """按 mode 返回 Gateway API 端口; 显式 port 优先 (7496/7497 TWS 仍可用)."""
    explicit = cfg.get("port")
    if explicit is not None:
        return int(explicit)
    mode = str(cfg.get("mode") or "paper").strip().lower()
    return _MODE_PORTS[mode]


_UNAVAILABLE_TTL = 60.0
#: 同一进程遇到外部程序占用 clientId 时最多换槽次数 (Error 326 会立即返回)
_CLIENT_ID_ATTEMPTS = 3
_client = None
_client_target: tuple[str, int, int] | None = None
_unavailable: tuple[str, float] | None = None
_unavailable_target: tuple[str, int, int] | None = None
# ib_async 连接不是线程安全的, 且 Gateway 对同一 clientId 只允许一条连接:
# 页面主线程 + 保温线程 + 汇率/搜索并发首次访问时会各自 connect, 多余连接
# 直接报 "client id already in use", 旧连接也被覆盖泄漏。建连与所有阻塞式
# 请求共用同一把可重入锁串行化: 同一连接上的并发 req/reply 会打乱 ib_async
# 的单事件循环与 wrapper 请求表。_client_lock 单独保护连接状态字段。
_client_lock = threading.RLock()
_io_lock = threading.RLock()

# IBKR 批量分块: 账户并发行情线有限额 (典型 100), 一次性 reqTickers 全部
# 合约 (自选 600+ 时) 超量的请求会被 IBKR 静默忽略 → ib_async 的 gather
# 永远等不到 future (RequestTimeout 默认 0 = 无超时) → 整页挂死; 未订阅的
# 合约则让 gather 抛错、整批结果全丢。按块发送 + 块内硬超时 + 空块预算兜底。
#
# 实测成本模型 (market_data_type=3 延迟行情, 本机 Gateway): reqTickers 有
# ~14s/次 的固定快照周期成本 (与块内合约数几乎无关, 50→14s, 150→18s),
# qualify ~0.04s/合约; 块越大越划算, 但受账户并发行情线限额约束。单合约
# 错误 (如 Error 354 未订阅) 只丢该合约, 不污染同块其它合约 (已实测)。
_IBKR_CHUNK = 100  # 每块合约数 (守住典型 100 并发限额; 大余额账户可调大)
_IBKR_CHUNK_TIMEOUT = 22.0  # 单块 (qualify+reqTickers) 硬超时 (s)
_IBKR_WASTED_BUDGET = 30.0  # 空块累计耗时预算 (s): 超过则放弃剩余块
_IBKR_EMPTY_GIVEUP = 2  # 连续空块 (无订阅/无数据): 放弃剩余块
# TTM 股息率兜底: generic tick 456 (dividends) *不能* 和 snapshot 一起用
# (IBKR 文档明确 snapshot 不允许 genericTickList), 因此用流式请求等 tick 59
# 到达后立即 cancel。只处理其它源拿不到 TTM 的少量代码, 块小 + 短超时,
# 避免未订阅账户把页面拖住。
_IBKR_DIV_CHUNK = 50
_IBKR_DIV_TIMEOUT = 4.0  # 单块等待 tick 59 的硬超时 (s)
_IBKR_DIV_BUDGET = 16.0  # 整次兜底的总预算 (s), 超出放弃剩余块
# 连上但零行情 (典型: 账户无所查市场的行情订阅): TTL 内跳过整个 IBKR 阶段,
# 否则每次冷启动都要白等块超时后才落默认源
_IBKR_NO_DATA_TTL = 300.0
_no_data_until: float = 0.0
# 合约名合格但 IBKR 查无此合约 (Error 200) 的代码: 静态无效代码每轮保温都会
# 重复打一遍 qualify/报错, 记 6h 冷却跳过, 失败提示仍由上一源回退覆盖。
_IBKR_BAD_CONTRACT_TTL = 6 * 3600.0
_bad_contracts_until: dict[str, float] = {}

# 同一 IBKR 账号在另一终端/设备开启实时行情会话时, reqTickers 会逐合约报
# Error 10197 ("No market data during competing live session"): 继续发剩余块
# 只会重复上百条日志并空等块超时。检测到后停止本轮 IBKR 取数并冷却, 由后续
# 数据源无缝接管 (外部会话退出后冷却结束自动恢复)。
_COMPETING_ERROR_CODE = 10197
_COMPETING_COOLDOWN = 300.0
_competing_until = 0.0
_ib_noise_filter_installed = False


class _CompetingSessionLogFilter(logging.Filter):
    """吞掉 ib_async 逐合约重复的 10197 日志, 由 _watch_ib_error 汇总成一条."""

    def filter(self, record) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001 - 日志格式化失败不拦截
            return True
        return "No market data during competing live session" not in msg


def _install_ib_noise_filter() -> None:
    global _ib_noise_filter_installed
    if _ib_noise_filter_installed:
        return
    _ib_noise_filter_installed = True
    logging.getLogger("ib_async.wrapper").addFilter(_CompetingSessionLogFilter())


def _watch_ib_error(reqId, errorCode, errorString, contract) -> None:
    """长期错误监听: 竞争会话 (10197) 触发冷却, 避免逐合约刷屏/空等."""
    global _competing_until
    try:
        code = int(errorCode)
    except (TypeError, ValueError):
        return
    if code != _COMPETING_ERROR_CODE:
        return
    now = time.time()
    first = now >= _competing_until
    _competing_until = max(_competing_until, now + _COMPETING_COOLDOWN)
    if first:
        logger.warning(
            "IBKR 检测到竞争实时行情会话 (Error 10197), "
            "暂停 IBKR 取数 %.0fs 并回退其它数据源",
            _COMPETING_COOLDOWN,
        )

# 历史K线分块: IBKR 1 日K单次请求上限 365 D (超限直接拒单, 进而静默回落
# yfinance), 5 年 (60 个月) 区间必须按此宽度分块从 end 往回拼。endDateTime
# 含当日, 故每块回退 (窗口宽+1) 天, 块间天然无重叠; 仍按 date 去重兜底。
_IBKR_MAX_HIST_DAYS = 365
_IBKR_HIST_PAUSE = 0.2  # 块间退让 (s): IBKR 历史数据请求有频率限额
_IBKR_HIST_EMPTY_GIVEUP = 2  # 连续空块: 放弃更早窗口 (标的上市晚于区间起点)
# 历史K线超时熔断: Gateway 的 HMDS 数据农场连接可能半死 —— 实时行情(
# reqTickers) 正常, 但 reqHistoricalData 发出去完全无响应, 只能等 22s 块超时
# 后回落默认源; 5 年区间 × 6 块会把页面拖住 2 分钟以上。实测重启 IB Gateway
# 后 ushmds 重新连上即恢复, 故超时一次后 TTL 内跳过整个 IBKR 历史阶段。
_IBKR_HIST_FAIL_TTL = 300.0
_hist_fail: tuple[float, str] | None = None  # (冷却截止, 原因)


def load_config(path: str | Path | None = None) -> dict:
    """读取 IBKR 配置: 真实文件(或 env/显式 path) 覆盖模板 ibkr.example.json 覆盖兜底默认.

    环境变量 IBKR_MODE (paper/live) 覆盖文件中的 mode; 显式 port 不受影响。
    """
    target = resolve_config_path(
        path, "IBKR_CONFIG", DEFAULT_CONFIG, EXAMPLE_CONFIG
    )
    cfg = merge_config(
        _FALLBACK,
        load_json_object(EXAMPLE_CONFIG),
        deep_keys=("exchanges",),
    )
    if target != EXAMPLE_CONFIG:
        cfg = merge_config(
            cfg, load_json_object(target), deep_keys=("exchanges",)
        )
    env_mode = os.environ.get("IBKR_MODE")
    if env_mode:
        cfg["mode"] = env_mode.strip().lower()
    return cfg


def _clear_session_guards() -> None:
    """清空与连接/账户绑定的进程内失败冷却."""
    global _no_data_until, _competing_until
    _no_data_until = 0.0
    _competing_until = 0.0
    _bad_contracts_until.clear()
    with _fx_fail_lock:
        _fx_fail_until.clear()
    reset_history_fail()


def reset() -> None:
    global _client, _client_target, _unavailable, _unavailable_target
    with _io_lock, _client_lock:
        old, _client = _client, None
        _client_target = None
        _unavailable = None
        _unavailable_target = None
        if old is not None:
            try:
                old.disconnect()
            except Exception:  # noqa: BLE001 - 关闭失败不影响重置状态
                pass
        # 连接已断开才释放 clientId 槽位, 让其它进程可立即接管。
        ibkr_client_ids.release()
        # 重置连接/配置后不复用旧的汇率失败冷却: 用户可能刚订阅行情包或换了账户。
        _clear_session_guards()


def has_connection() -> bool:
    """当前进程是否持有可用的 IBKR 连接 (不建立新连接).

    供 TTM 股息率兜底等场景判断: ``use_ibkr`` 关闭但本进程刚为行情连过
    Gateway 时, 仍然值得尝试 generic tick 456; 判断失败也不应改变连接状态。
    """
    with _io_lock:
        client = _client
        if client is None:
            return False
        try:
            return bool(client.isConnected())
        except Exception:  # noqa: BLE001 - 连接对象状态异常按未连接处理
            return False


def _ib_module():
    try:
        import ib_async as m

        return m
    except ImportError:
        pass
    try:
        import ib_insync as m

        return m
    except ImportError as e:
        raise RuntimeError("未安装 ib_async (pip install ib_async)") from e


def _get_client(cfg: dict):
    with _io_lock, _client_lock:
        return _get_client_locked(cfg)


def _client_identity(cfg: dict) -> tuple[str, int, int]:
    """连接身份: host + 实际端口 + 市场数据类型.

    同一进程里 UI 导入页可选 paper/live 或改动配置; 仅凭 ``isConnected()``
    复用旧连接会串到另一个账户/端口 (例如实盘导入读到模拟盘持仓)。
    """
    return (
        str(cfg["host"]),
        _mode_port(cfg),
        int(cfg["market_data_type"]),
    )


def _get_client_locked(cfg: dict):
    global _client, _client_target, _unavailable, _unavailable_target
    required_keys = ["host", "client_id", "connect_timeout", "market_data_type"]
    for k in required_keys:
        if k not in cfg:
            _unavailable = (f"配置缺失: {k}", time.time())
            _unavailable_target = None
            return None
    mode = str(cfg.get("mode") or "paper").strip().lower()
    if mode not in _MODE_PORTS:
        _unavailable = (f"未知 mode: {mode!r} (可选: paper/live)", time.time())
        _unavailable_target = None
        return None
    try:
        target = _client_identity(cfg)
    except (TypeError, ValueError) as e:
        _unavailable = (f"配置无效: {e}", time.time())
        _unavailable_target = None
        return None
    if _client is not None:
        try:
            connected = bool(_client.isConnected())
        except Exception:  # noqa: BLE001 - 状态异常按已断开处理
            connected = False
        # _client_target is None 兼容测试/外部直接注入的假连接.
        if connected and (_client_target is None or _client_target == target):
            return _client
        old = _client
        _client = None
        _client_target = None
        if old is not None:
            try:
                old.disconnect()
            except Exception:  # noqa: BLE001 - 关闭旧连接失败不阻断重连
                pass
        # 换到另一个 Gateway/账户后旧订阅/历史失败冷却不再适用.
        _clear_session_guards()
    if _unavailable is not None:
        # 失败冷却按目标隔离: paper 连不上不能挡住切换到 live 的首次尝试.
        if _unavailable_target is None or _unavailable_target == target:
            if time.time() - _unavailable[1] < _UNAVAILABLE_TTL:
                return None
        _unavailable = None
        _unavailable_target = None
    try:
        base_client_id = int(cfg["client_id"])
    except (TypeError, ValueError):
        base_client_id = 17
    # 同一 clientId 被其它进程占用时 Gateway 会立即回 Error 326; 换下一个
    # 空闲槽位重试。本地进程之间的冲突已由槽位锁避免, 这里只兜底外部程序。
    tried: set[int] = set()
    for attempt in range(_CLIENT_ID_ATTEMPTS):
        client_id = ibkr_client_ids.acquire(base_client_id, exclude=tried)
        ib = None
        collisions: list[str] = []

        def _on_ib_error(reqId, errorCode, errorString, contract, _sink=collisions):
            if int(errorCode) == 326:
                _sink.append(str(errorString or "client id already in use"))

        try:
            _install_ib_noise_filter()
            m = _ib_module()
            ib = m.IB()
            ib.errorEvent += _on_ib_error
            kwargs = dict(
                clientId=client_id,
                timeout=float(cfg["connect_timeout"]),
                readonly=True,
            )
            try:
                kwargs["fetchFields"] = m.StartupFetchNONE
            except AttributeError:
                pass
            ib.connect(
                cfg["host"],
                _mode_port(cfg),
                **kwargs,
            )
            ib.errorEvent += _watch_ib_error
            # ib_async 默认 RequestTimeout=0 (无超时): reqTickers 对不返回的合约
            # 会永久挂起并拖死页面。统一给所有阻塞请求上硬超时。
            ib.RequestTimeout = _IBKR_CHUNK_TIMEOUT
            ib.reqMarketDataType(int(cfg["market_data_type"]))
            stale, _client = _client, ib
            _client_target = target
            if stale is not None:
                # 旧连接已断但仍持有 socket/后台线程: 覆盖前显式关闭, 否则每次
                # 重连都泄漏一条连接和一个 ib_async 事件循环线程。
                try:
                    stale.disconnect()
                except Exception:  # noqa: BLE001 - 关闭旧连接失败不应否定新连接
                    pass
            _clear_session_guards()
            if client_id != base_client_id:
                logger.info(
                    "IBKR client_id %s 已被占用, 本进程改用 %s",
                    base_client_id,
                    client_id,
                )
            return ib
        except Exception as e:
            # connect 成功但后续握手/市场数据类型设置失败时, 连接已建立;
            # 不 disconnect 会留下一条 socket + ib_async 事件循环线程。
            if ib is not None:
                try:
                    ib.disconnect()
                except Exception:  # noqa: BLE001 - 清理失败不掩盖真实错误
                    pass
            ibkr_client_ids.release(client_id)
            if collisions and attempt < _CLIENT_ID_ATTEMPTS - 1:
                tried.add(client_id)
                continue
            if collisions:
                reason = (
                    f"IBKR clientId 冲突 (已尝试 {sorted(tried | {client_id})}): "
                    f"{collisions[-1]}"
                )[:400]
            else:
                reason = _conn_fail_reason(e, cfg)
            _unavailable = (reason, time.time())
            _unavailable_target = target
            return None
        finally:
            if ib is not None:
                try:
                    ib.errorEvent -= _on_ib_error
                except Exception:  # noqa: BLE001 - 事件解绑失败不影响连接结果
                    pass
    return None


def _conn_fail_reason(err: Exception, cfg: dict) -> str:
    """连接类失败附带排障提示: Gateway 是否运行 / 端口与 mode 是否匹配."""
    ename = type(err).__name__
    detail = str(err).strip()
    msg = f"{ename}: {detail}"[:160] if detail else ename
    text = detail.lower()
    if (
        "connectionrefuse" in ename.lower()
        or "timeout" in ename.lower()
        or "timeout" in text
        or "connect call failed" in text
    ):
        port = _mode_port(cfg)
        mode = str(cfg.get("mode") or "paper").strip().lower()
        msg += (
            f" — 请检查 IB Gateway/TWS 是否已运行且 API 已启用: "
            f"当前 mode={mode} → 端口 {port} (live=4001 / paper=4002 / "
            f"TWS=7496/7497; ibkr.json 可显式写 port)"
        )
    return msg[:400]


@dataclass(frozen=True)
class ContractSpec:
    symbol: str
    exchange: str
    currency: str
    trading_class: str = ""


def contract_spec(p: ParsedSymbol, exchanges: dict | None = None) -> ContractSpec:
    ex = exchanges if exchanges is not None else load_config().get("exchanges") or {}
    if p.market is Market.US:
        # 美股类别股 Yahoo 用连字符 (BRK-B), IBKR 合约库用空格 (BRK B):
        # 连字符直传 qualifyContracts 会查无合约
        symbol = p.yahoo.replace("-", " ")
        return ContractSpec(symbol, ex.get("US", "SMART"), "USD")
    code, _, suffix = p.yahoo.rpartition(".")
    if p.market in (Market.CN, Market.BJ):
        if p.is_b_share:
            if code.startswith("900"):
                return ContractSpec(
                    code, ex.get("SHSE", "SHSE"), "USD", trading_class=code
                )
            if code.startswith("200"):
                return ContractSpec(
                    code, ex.get("SZSE", "SZSE"), "HKD", trading_class=code
                )
        # A股经沪深港通在 IBKR 交易: 沪=SEHKNTL, 深=SEHKSZSE, 科创板=SEHKSTAR;
        # 计价为 CNH (离岸人民币), CNY/SSE/SZSE/SMART 均不被 IBKR 合约库识别
        if p.market is Market.BJ:
            # 北交所无沪深港通通道: IBKR 不提供, 落 SEHKNTL 会查无合约,
            # 快速失败让调用方回退 akshare/yfinance
            return ContractSpec(code, ex.get("BJ", "SEHKNTL"), "CNH")
        # 科创板 (.SS 68 开头) 走 SEHKSTAR, 其余沪股走 SEHKNTL
        if suffix == "SS" and code.startswith("68"):
            return ContractSpec(code, ex.get("CN_STAR", "SEHKSTAR"), "CNH")
        if suffix == "SS":
            return ContractSpec(code, ex.get("CN_SH", "SEHKNTL"), "CNH")
        return ContractSpec(code, ex.get("CN_SZ", "SEHKSZSE"), "CNH")
    if p.market is Market.HK:
        # 港股是多柜台 (HKEX Multi-Counter): 同一标的有 HKD 主柜台 / RMB 柜台
        # (8 开头 5 位, 如 82318.HK) / USD 柜台 (如 9804.HK PP越南-U) 三个独立代码,
        # 分别以 HKD/CNH/USD 计价, 且 Yahoo 代码形态上无法区分 (9988.HK 是 HKD,
        # 9804.HK 是 USD)。硬编码 currency=HKD 会让后两种柜台 qualify 查无合约
        # (Error 200) 而整只回退 yfinance。留空 currency 让 IBKR 按代码自行补全
        # (每个柜台代码在 SEHK 唯一, qualify 必得唯一合约), 真实币种由返回的
        # ticker.contract.currency 读回 (见 quote_from_ticker)。
        return ContractSpec(code.lstrip("0") or code, ex.get("HK", "SEHK"), "")
    if p.market is Market.DE:
        return ContractSpec(code, ex.get("DE", "IBIS"), "EUR")
    if p.market is Market.NL:
        # 荷兰 Euronext Amsterdam (XAMS): IBKR 交易所代号 AEB, 欧元计价,
        # 合约 symbol 与 Yahoo 一致 (PRX / ASML / AD)
        return ContractSpec(code, ex.get("NL", "AEB"), "EUR")
    if p.market is Market.GB:
        if suffix == "IL":
            # LSE 国际挂盘 (IOB): Yahoo 后缀 .IL (KAP.IL Kazatomprom GDR)。IOB 合约
            # symbol 不带尾点 (尾点是 LSE 主板合约库的怪癖), 且币种混杂 (KAP=USD,
            # 亦有 GBP/EUR 计价线) —— 留空 currency 让 IBKR 按代码补全, 真实币种从
            # ticker.contract.currency 读回 (同港股/SGX 多币种柜台的处理)
            return ContractSpec(code, ex.get("GB_IOB", "LSEIOB1"), "")
        # LSE 合约 symbol 带尾点 (BP./HSBA./VOD.); 裸代码 qualify 查无合约
        return ContractSpec(code + ".", ex.get("GB", "LSE"), "GBP")
    if p.market is Market.CA:
        # 加拿大三所: TSX(TSE) / TSXV(TSXV) / CSE(CSE) / NEO(Cboe Canada, NEOE);
        # .CN/.NE 误入 TSE 会让 qualifyContracts 报无安全定义
        if suffix == "V":
            return ContractSpec(code, ex.get("CA_V", "VENTURE"), "CAD")
        if suffix == "CN":
            return ContractSpec(code, ex.get("CA_CN", "CSE"), "CAD")
        if suffix == "NE":
            return ContractSpec(code, ex.get("CA_NE", "NEOE"), "CAD")
        return ContractSpec(code, ex.get("CA", "TSE"), "CAD")
    if p.market is Market.AU:
        return ContractSpec(code, ex.get("AU", "ASX"), "AUD")
    if p.market is Market.SG:
        # SGX 同时存在 SGD 计价 (D05.SI 星展 / C6L.SI 新航) 与 USD 计价 (D01.SI /
        # NIO.SI 等) 的证券, Yahoo 的 .SI 后缀不带币种信息。硬编码 SGD 会让 USD
        # 证券 qualify 查无合约 (Error 200) 而回退 yfinance; 留空 currency 由 IBKR
        # 按代码补全, 真实币种从 ticker.contract.currency 读回。
        return ContractSpec(code, ex.get("SG", "SGX"), "")
    if p.market is Market.BR:
        # B3 (圣保罗): Yahoo 后缀 .SA (PETR4.SA); IBKR 合约库交易代码无后缀数字。
        # 交易所代号现行为 "B3" (旧代号 BVMF 已下线, 直传会报「交易所无效」)
        return ContractSpec(code, ex.get("BR", "B3"), "BRL")
    if p.market is Market.JP:
        # 东京证券交易所 (JPX): Yahoo 后缀 .T (9984.T 软银); IBKR 合约库 symbol
        # 同为不带前导零的 4 位数字, 交易所代号 TSEJ (IBKR 官方产品清单口径)
        return ContractSpec(code, ex.get("JP", "TSEJ"), "JPY")
    if p.market is Market.KR:
        # 韩国交易所: Yahoo 后缀 .KS=KOSPI 主板 (005930.KS 三星电子), IBKR 交易所
        # 代号 KRX; .KQ=KOSDAQ (035720.KQ), IBKR 代号 KOSDAQ。两板合约 symbol 同为
        # 6 位带前导零数字, 币种 KRW, 只能按后缀区分路由
        if suffix == "KQ":
            return ContractSpec(code, ex.get("KR_KQ", "KOSDAQ"), "KRW")
        return ContractSpec(code, ex.get("KR", "KRX"), "KRW")
    raise ValueError(f"不支持的市场: {p.market}")


def _is_pence_quote(yahoo_symbol: str, raw_ccy: str) -> bool:
    """IBKR 对该合约的报价是否便士口径 (需 ÷100 折成英镑).

    LSE 主板/AIM (.L/.AL): contract_spec 请求 currency=GBP 的英镑柜台, 而 IBKR
    (同 LSE/Yahoo) 对英镑柜台以**便士**报价、currency 仍报 GBP; 显式 GBp/GBX
    同理 (大小写混用)。IBKR 自报其他币种 (如 LSE 上市的美元计价 ETF HEAL.L)
    时按面值, 不能再 ÷100。
    .IL (LSE 国际挂盘 IOB) 不在此列: contract_spec 对其请求空币种, IBKR 自报
    真实交易币种 (KAP.IL=USD 64.4, 亦有 GBP/EUR 计价线), 按市场一律 ÷100 会把
    美元报价折成 1/100。
    行情 (quote_from_ticker) 与成本 (positions_to_rows 的 avgCost) 共用本判定,
    两者本就同单位 (IBKR 的每股价格字段)。
    """
    # 大小写混用的 GBp/GBX 必须在 upper() 前交给 is_pence: "GBp".upper()
    # 会变成与英镑本体相同的 "GBP", 从而漏掉 ÷100。
    if is_pence(raw_ccy):
        return True
    ccy = (raw_ccy or "").strip().upper()
    suffix = yahoo_symbol.rsplit(".", 1)[-1].upper() if "." in yahoo_symbol else ""
    return ccy == "GBP" and suffix in ("L", "AL")


def quote_from_ticker(yahoo_symbol: str, ticker) -> Quote | None:
    price = None
    try:
        price = _f(ticker.marketPrice())
    except Exception:
        price = None
    if price is None or price <= 0:
        price = _f(getattr(ticker, "last", None))
    if price is None or price <= 0:
        price = _f(getattr(ticker, "close", None))
    if price is None or price <= 0:
        return None
    close = _f(getattr(ticker, "close", None))
    contract = getattr(ticker, "contract", None)
    raw_ccy = str(getattr(contract, "currency", "") or "")
    if not raw_ccy:
        return None
    chg = None
    if close and close > 0:
        chg = (price / close - 1) * 100
    # LSE 便士口径: contract_spec 对英股请求 currency=GBP 的英镑柜台, 而 IBKR
    # (同 LSE/Yahoo) 对英镑柜台以**便士**报价、currency 仍报 GBP —— is_pence
    # ("GBP") 为假会漏掉 ÷100, 英股价格放大 100 倍。与 yfinance 路径
    # (global_stocks: GB 市场缺币种时按便士兜底, 自报币种优先) 对齐:
    # IBKR 自报 GBp/GBX 或 (GBP + LSE 主板/AIM 后缀) 才 ÷100, 自报 USD/EUR 的
    # LSE 线 (如美元计价 ETF) 与 .IL (IOB) 按面值 (判定见 _is_pence_quote)。
    if _is_pence_quote(yahoo_symbol, raw_ccy):
        currency = "GBP"
        price = price / 100
        if close:
            close = close / 100
    else:
        currency = raw_ccy.upper()
    # 港股人民币柜台经 IBKR 报 CNH (离岸人民币), 与本项目 CNY 口径统一 (与长桥
    # _currency_for 一致): 否则汇率层只认 CNY, CNH 会落 missing 无法折算。
    if currency == "CNH":
        currency = "CNY"
    return Quote(
        symbol=yahoo_symbol,
        name="",
        price=price,
        prev_close=close,
        change_pct=chg,
        currency=currency,
        source="ibkr",
    )


def _claims_global(p: ParsedSymbol) -> bool:
    """IBKR 认领范围: 全球域 (美股/港股/德荷英加澳新/日韩).

    A股/B股/北交所始终走 akshare→yfinance (CNY 实时价, 分域记账规范);
    crypto/index 无 IBKR 合约。不认领的交回调用方默认链。
    """
    return p.market not in (
        Market.CN,
        Market.BJ,
        Market.CRYPTO,
        Market.INDEX,
    )


def _skip_exchanges(cfg: dict | None) -> set[str]:
    """配置的跳过交易所集合 (大小写不敏感)."""
    raw = (cfg or {}).get("skip_exchanges")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set)):
        return set()
    return {str(x).strip().upper() for x in raw if str(x).strip()}


def claims_symbol(p: ParsedSymbol, cfg: dict | None = None) -> bool:
    """该代码是否应由 IBKR 取数 (全球域且不在 skip_exchanges 中)."""
    if not _claims_global(p):
        return False
    skips = _skip_exchanges(cfg)
    if not skips:
        return True
    try:
        spec = contract_spec(p, (cfg or {}).get("exchanges", {}))
    except (ValueError, KeyError, TypeError):
        return True
    return str(spec.exchange or "").strip().upper() not in skips


def claimable(
    parsed: list[ParsedSymbol], cfg: dict | None = None
) -> list[ParsedSymbol]:
    """过滤出应由 IBKR 取数的代码 (配置只读一次)."""
    cfg = cfg or load_config()
    return [p for p in parsed if claims_symbol(p, cfg)]


def get_quotes_ibkr(
    parsed: list[ParsedSymbol], cfg: dict | None = None
) -> tuple[dict[str, Quote], str | None]:
    # 认领过滤先于连接: 全部不认领/skip_exchanges 跳过时不建 Gateway 会话
    cfg = cfg or load_config()
    claimed = claimable(parsed, cfg)
    if not claimed:
        return {}, None
    global _no_data_until
    with _io_lock:
        # 刚检测过「连上但零行情」(无订阅): TTL 内跳过, 不重复白等块超时
        now = time.time()
        if now < _competing_until:
            return (
                {},
                "IBKR 检测到竞争实时行情会话 (Error 10197), 冷却中, "
                "已回退默认数据源",
            )
        if now < _no_data_until:
            return {}, "暂无行情数据 (刚检测过, 稍后自动重试), 已回退默认数据源"
        # 已知 IBKR 合约库查无此代码 (Error 200): 冷却期内不再每轮重试
        expired = [k for k, until in _bad_contracts_until.items() if until <= now]
        for k in expired:
            _bad_contracts_until.pop(k, None)
        claimed = [p for p in claimed if p.yahoo not in _bad_contracts_until]
        if not claimed:
            return {}, None
        ib = _get_client(cfg)
        if ib is None:
            reason = _unavailable[0] if _unavailable else "不可用"
            return {}, reason
        m = _ib_module()
        quotes: dict[str, Quote] = {}
        empty_streak = 0
        wasted = 0.0  # 空块累计耗时 (有数据的块不计): 无订阅/超限额时及时收手
        exhausted = True  # 是否跑完所有块 (提前 break = False)
        qualified_total = 0
        failed_chunks = 0  # reqTickers 抛错/超时的块: 不能据此判定「无订阅」
        for start in range(0, len(claimed), _IBKR_CHUNK):
            if start:
                time.sleep(0.3)  # 块间轻微退让, 避免打满 IBKR 消息频率
            t_chunk = time.time()
            chunk_stats: dict[str, int] = {}
            got = _ibkr_chunk_quotes(
                ib, m, claimed[start : start + _IBKR_CHUNK], cfg, chunk_stats
            )
            qualified_total += chunk_stats.get("qualified", 0)
            failed_chunks += chunk_stats.get("failed", 0)
            quotes.update(got)
            if time.time() < _competing_until:
                exhausted = False
                if not quotes:
                    return (
                        {},
                        "IBKR 检测到竞争实时行情会话 (Error 10197), "
                        "已回退默认数据源",
                    )
                break
            if got:
                empty_streak = 0
                wasted = 0.0
            else:
                empty_streak += 1
                wasted += time.time() - t_chunk
                if (
                    empty_streak >= _IBKR_EMPTY_GIVEUP
                    or wasted > _IBKR_WASTED_BUDGET
                ):
                    exhausted = False
                    break  # 连续空块/空块耗时超预算: 剩余合约交回默认数据源
        if (
            not quotes
            and exhausted
            and qualified_total > 0
            and failed_chunks == 0
        ):
            # 仅当**所有块都成功返回、确有合约合格却零行情** (确认账户无所查
            # 市场订阅) 才负缓存; 单个无效代码 (qualify 全失败)、请求异常/
            # 超时或提前 break 都不写, 否则一次网络抖动会误伤后续 5 分钟全部
            # IBKR 请求。
            _no_data_until = time.time() + _IBKR_NO_DATA_TTL
        return quotes, None


def _qualify_contract_pairs(
    ib, m, chunk: list[ParsedSymbol], cfg: dict
) -> list[tuple[object, str]]:
    """一块 ParsedSymbol → [(合格合约, yahoo)]; 全部失败返回 [].

    qualifyContracts 会原地填充成功合约的 conId; 失败项在返回值中可能是
    None (当前 ib_async) 或被直接过滤掉 (旧版本)。前者按位置取即可; 后者
    若仍按位置 zip 会整体错位, 把 A 的价格写到 B 的代码上。长度不一致时
    按返回对象身份过滤输入合约, 保证配对不漂移。
    """
    pairs = []
    for p in chunk:
        spec = contract_spec(p, cfg.get("exchanges"))
        c = m.Contract()
        c.symbol = spec.symbol
        c.secType = "STK"
        c.exchange = spec.exchange
        c.currency = spec.currency
        if spec.trading_class:
            c.tradingClass = spec.trading_class
        pairs.append((p.yahoo, c))
    try:
        qualified = ib.qualifyContracts(*[c for _, c in pairs])
    except Exception:
        return []
    if len(qualified) == len(pairs):
        good = [
            (c, y) for c, (y, _) in zip(qualified, pairs) if c is not None
        ]
    else:
        ok_ids = {id(c) for c in qualified if c is not None}
        good = [
            (c, y)
            for y, c in pairs
            if id(c) in ok_ids or getattr(c, "conId", 0)
        ]
    good_yahoo = {y for _c, y in good}
    until = time.time() + _IBKR_BAD_CONTRACT_TTL
    for y, c in pairs:
        if y not in good_yahoo and not getattr(c, "conId", 0):
            _bad_contracts_until[y] = until
    return good


def _ibkr_chunk_quotes(
    ib,
    m,
    chunk: list[ParsedSymbol],
    cfg: dict,
    stats: dict | None = None,
) -> dict[str, Quote]:
    """一块合约的行情: qualify → reqTickers → 提价。

    块内硬超时由 ib.RequestTimeout 保证 (连接时统一设置); 单块失败
    (超时/IBKR 报错) 返回 {} 由调用方计数, 不中断其余块, 也不抛到页面。
    stats["qualified"] 回填本块合格合约数 (区分「无订阅」与「代码无效」)。
    """
    good = _qualify_contract_pairs(ib, m, chunk, cfg)
    if not good:
        return {}
    if stats is not None:
        stats["qualified"] = len(good)
    try:
        tickers = ib.reqTickers(*[c for c, _ in good])
    except Exception:
        if stats is not None:
            stats["failed"] = 1
        return {}
    by_id = {id(c): y for c, y in good}
    out: dict[str, Quote] = {}
    for t in tickers:
        y = by_id.get(id(t.contract))
        if not y:
            continue
        q = quote_from_ticker(y, t)
        if q:
            out[y] = q
    return out


def _ibkr_enabled() -> bool:
    """settings.json 的 use_ibkr 是否开启 (用于决定 TTM 兜底要不要建连)."""
    try:
        from . import storage

        return bool(
            storage.load_settings(storage.SETTINGS_PATH).get("use_ibkr")
        )
    except Exception:  # noqa: BLE001 - 设置读失败按未启用处理
        return False


def fetch_dividend_yields(
    symbols: list[str], cfg: dict | None = None
) -> dict[str, float | None]:
    """批量取 IBKR TTM 股息率 (百分数) → {yahoo: pct | None}.

    IBKR generic tick 456 返回 ``ticker.dividends.past12Months`` (过去 12 个月
    每股分红); 除以现价即 TTM 股息率。snapshot 模式不允许 genericTickList,
    因此这里用流式 ``reqMktData(..., "456")`` 等 tick 59 到达后立即 cancel。

    只处理 IBKR 认领的全球股票域 (A股/B股/北交所/加密/指数跳过)。返回字典
    包含已请求的代码: None 表示「已请求但没拿到可用股息数据」, 由调用方继续
    回落 EODHD 或写负缓存; 未返回的代码表示 IBKR 不可用/合约未识别, 不视为
    确认无数据。整次兜底有总预算, 未处理完的代码留给下一轮。
    """
    cfg = cfg or load_config()
    parsed: list[ParsedSymbol] = []
    for raw in dict.fromkeys(str(s).strip() for s in symbols):
        if not raw:
            continue
        try:
            p = _parse_symbol(raw)
        except ValueError:
            continue
        if not claims_symbol(p, cfg):
            continue
        parsed.append(p)
    if not parsed:
        return {}

    # 不因为 TTM 兜底而替用户新建 IBKR 连接: 已有连接 (行情/汇率刚用过)
    # 或 settings.use_ibkr=true 时才尝试; 否则直接交给 EODHD/空值。
    connected = False
    if _client is not None:
        try:
            connected = bool(_client.isConnected())
        except Exception:  # noqa: BLE001 - 连接对象状态异常按未连接处理
            connected = False
    if not connected and not _ibkr_enabled():
        return {}

    with _io_lock:
        ib = _get_client(cfg)
        if ib is None:
            return {}
        m = _ib_module()

        out: dict[str, float | None] = {}
        deadline = time.time() + _IBKR_DIV_BUDGET
        for start in range(0, len(parsed), _IBKR_DIV_CHUNK):
            if time.time() >= deadline:
                break
            chunk = parsed[start : start + _IBKR_DIV_CHUNK]
            good = _qualify_contract_pairs(ib, m, chunk, cfg)
            if not good:
                continue

            tickers: list[tuple[str, object, object]] = []
            for contract, yahoo in good:
                try:
                    ticker = ib.reqMktData(contract, "456", False, False, [])
                except Exception:  # noqa: BLE001 - 单合约失败跳过
                    continue
                tickers.append((yahoo, contract, ticker))
            if not tickers:
                continue

            # 等 tick 59; 未订阅/无股息数据的合约不会发该 tick, 到点后按 None 处理
            end = min(deadline, time.time() + _IBKR_DIV_TIMEOUT)
            while time.time() < end:
                if all(
                    getattr(t, "dividends", None) is not None
                    for _, _, t in tickers
                ):
                    break
                try:
                    ib.waitOnUpdate(
                        timeout=max(0.05, min(0.5, end - time.time()))
                    )
                except Exception:  # noqa: BLE001 - 超时/连接抖动按本轮无数据处理
                    break

            for yahoo, contract, ticker in tickers:
                try:
                    dividends = getattr(ticker, "dividends", None)
                    if dividends is None:
                        # 已订阅但没等到 tick: 记为确认无数据, 避免每次 rerun 都
                        # 重新等满超时 (行情订阅/权限问题同样落这里)
                        out[yahoo] = None
                        continue
                    past = _f(getattr(dividends, "past12Months", None))
                    q = quote_from_ticker(yahoo, ticker)
                    price = (
                        q.price
                        if q is not None
                        else _f(getattr(ticker, "last", None))
                    )
                    if (
                        past is None
                        or past < 0
                        or price is None
                        or price <= 0
                    ):
                        out[yahoo] = None
                        continue
                    out[yahoo] = past / price * 100.0
                finally:
                    try:
                        ib.cancelMktData(contract)
                    except Exception:  # noqa: BLE001 - 清理失败不影响结果
                        pass
        return out


_A_SHARE_SH_PREFIX = ("5", "6", "9")
_A_SHARE_BJ_PREFIX = ("4", "8")


def search_matches(pattern: str, cfg: dict | None = None) -> list[dict] | None:
    """IBKR 合约模糊搜索 (reqMatchingSymbols); 返回归一化行, 不可用返回 None.

    行: {symbol, exchange, primary_exchange, currency, long_name}。
    仅本机 Gateway 在线时可用; 调用方 (global provider search) 据此降级。
    """
    pat = (pattern or "").strip()
    if not pat or len(pat) < 2 or not pat.isascii():
        return []  # IBKR 只匹配 ASCII 代码/名称片段; 空参数直接无结果
    cfg = cfg or load_config()
    with _io_lock:
        ib = _get_client(cfg)
        if ib is None:
            return None
        try:
            descs = ib.reqMatchingSymbols(pat)
        except Exception:
            return None
        out: list[dict] = []
        for d in descs or []:
            c = getattr(d, "contract", None)
            if c is None or getattr(c, "secType", "") != "STK":
                continue
            out.append(
                {
                    "symbol": str(getattr(c, "symbol", "") or "").strip(),
                    "exchange": str(getattr(c, "exchange", "") or "").strip(),
                    "primary_exchange": str(
                        getattr(c, "primaryExchange", "") or ""
                    ).strip(),
                    "currency": str(getattr(c, "currency", "") or "").strip(),
                    "long_name": str(getattr(c, "longName", "") or "").strip(),
                }
            )
        return out


def ibkr_to_yahoo(
    symbol: str, exchange: str, primary_exchange: str, currency: str
) -> str | None:
    """IBKR 合约四要素 → 内部规范 (Yahoo) 代码; 无法映射返回 None (进 skipped).

    SMART/空 exchange 时以 primaryExchange 为准。IOB (LSE 国际挂盘) → .IL:
    KAP.IL Kazatomprom GDR (IOB/USD) —— 不能落进 GBP/USD 兜底分支拼出
    KAP.L / 裸 KAP, 两者在 yfinance 都取不到行情。
    """
    raw = str(symbol).strip()
    # LSE 合约 symbol 带尾点 (BP./HSBA./VOD., 本文件 contract_spec 依赖这一点):
    # 不剥掉会拼出 "BP..L" (parse 不报错, 之后永远取不到行情)
    sym = raw.replace(" ", "-").rstrip(".")
    ex = (exchange or "").upper()
    prim = (primary_exchange or "").upper()
    ccy = (currency or "").upper()
    # SMART/空 等通用路由代号不携带真实交易所信息, 此时以 primaryExchange 为准,
    # 否则 SMART+SHSE 的沪 B 股会误判为美股, SMART+SZSE 的深 B 股会误判为港股
    exkey = prim if ex in ("", "SMART", "BESTEXEC") else ex
    # B 股: 沪 B 以 USD、深 B 以 HKD 计价的 9xxxxx/2xxxxx 六位代码。
    # 交易所/primaryExchange 可能缺失 (SMART + 空), 因此必须先按代码形态判定,
    # 否则沪 B 会被当成美股 (裸代码)、深 B 会被当成港股 (.HK)。
    if len(raw) == 6 and raw.isdigit() and ccy in ("USD", "HKD"):
        if raw.startswith("900"):
            return f"{raw}.SS"
        if raw.startswith("200"):
            return f"{raw}.SZ"
    if ccy in ("CNY", "CNH"):
        # 沪深港通 A 股经 IBKR 交易挂 SEHK 通道但报 CNY/CNH (见 contract_spec
        # 用 CNH 请求); 港股人民币柜台 (HKEX RMB counter, 8 开头 5 位如 82318)
        # 也以 CNY 交易。CNH (离岸人民币) 与 CNY 都要认, 否则 A股持仓全落 skipped。
        # 两者都要先于代码前缀判定: 柜台 82318+SEHK 的 8 恰在北交所前缀里,
        # 误判会落成 82318.BJ。通道与柜台以「交易所 + 代码形态」区分:
        # 沪深港通代码 6 位, 柜台 lstrip 后 ≤5 位且 8 开头 (与北交所 830/430/920 不重叠)。
        if exkey in ("SEHK", "HKEX") and len(raw) == 5 and raw.isdigit() and raw.startswith("8"):
            code = raw.lstrip("0") or "0"
            return f"{code.zfill(4)}.HK"
        if raw[:1] in _A_SHARE_BJ_PREFIX or raw.startswith("920"):
            return f"{raw}.BJ"
        if raw[:1] in _A_SHARE_SH_PREFIX:
            return f"{raw}.SS"
        return f"{raw}.SZ"
    if ccy == "HKD" or exkey in ("SEHK", "HKEX"):
        if exkey == "SZSE":
            return f"{sym}.SZ"
        code = raw.lstrip("0") or "0"
        return f"{code.zfill(4)}.HK"
    # 仅德国交易所 (IBIS/Xetra, FWB/法兰克福, GETX, SWB/斯图加特等) 映射 .DE;
    # 不再用裸 ccy=="EUR" 兜底 —— 那会把泛欧所 (SBF/AEB/EBR/MTA) 也错映射到
    # 一个错误或不存在的德国代码。欧元所中已支持德股 (.DE) 与荷兰股 (.AS),
    # 其余 (巴黎/布鲁塞尔/米兰/马德里等) 仍落 None 进 skipped
    if exkey in ("IBIS", "IBISX", "FWB", "GETX", "GETXEX", "SWB"):
        return f"{sym}.DE"
    # 荷兰 Euronext Amsterdam: IBKR 代号 AEB (primaryExchange), 部分链路报
    # AMS/XAMS; Yahoo 规范后缀 .AS。不能落进欧元所 "不支持" 分支, 否则
    # 阿姆斯特丹持仓全部进 skipped
    if exkey in ("AEB", "AMS", "XAMS"):
        return f"{sym}.AS"
    # LSE 国际挂盘 (IOB, International Order Book): Kazatomprom GDR (KAP.IL) 等
    # 国际板证券, Yahoo 规范后缀 .IL。必须前置于下面的 GBP / USD 兜底分支:
    # IOB 合约币种混杂 (KAP=USD, 亦有 GBP/EUR 计价线), 按 ccy 落进 GBP 分支会
    # 拼出 .L (KAP.L, yfinance 无此代码)、落进 USD 分支会拼出裸代码 KAP 被当成
    # 美股 —— 而该代码在美股早已退市 (KapStone), 取数必然无行情结果。
    # IBKR 实际交易所代号为 LSEIOB1 (旧代码/旧配置写 IOB); SMART 路由经
    # exkey=primaryExchange 归一本分支。
    if exkey in ("IOB", "LSEIOB1"):
        return f"{sym}.IL"
    if ccy in ("GBP", "GBX") or exkey in ("LSE", "LSEETF"):
        return f"{sym}.L"
    # 加拿大: Yahoo 后缀按交易所区分 (CSE=.CN, Cboe Canada/NEO=.NE, TSXV=.V, 其余=.TO);
    # 必须在 ccy == "CAD" 兜底之前判定, 否则所有加元持仓都会被当成 TSX
    # CXI = IBKR 部分行情链路对 CSE 的别名代号
    if exkey in ("CSE", "CXI", "XCNQ"):
        return f"{sym}.CN"
    # NEOE = Cboe Canada (NEO) 现行交易所代号, 与 contract_spec 的默认值对应
    if exkey in ("NEO", "NEOEX", "NEOE"):
        return f"{sym}.NE"
    if ccy == "AUD" or exkey == "ASX":
        return f"{sym}.AX"
    if ccy == "SGD" or exkey in ("SGX", "SES"):
        return f"{sym}.SI"
    if ccy == "BRL" or exkey in ("BVMF", "BOVESPA", "B3"):
        return f"{sym}.SA"
    # 日本 (东京, TSEJ): JPY 为东京独有币种, 裸 ccy 兜底安全; 交易所别名含
    # JPX 内部代号。注意不能收裸 "TSE" —— 那是多伦多 (TSX) 的 IBKR 代号
    if ccy == "JPY" or exkey in ("TSEJ", "XJPX", "JPX"):
        return f"{sym}.T"
    # 韩国: KRW 为韩国独有币种; KOSDAQ 分支必须前置 (KRX/KSE 是 KOSPI 口径,
    # 落进 KRW 兜底会得到 .KS, 而 KOSDAQ 板应为 .KQ)
    if exkey in ("KOSDAQ", "XKOS"):
        return f"{sym}.KQ"
    if ccy == "KRW" or exkey in ("KRX", "KSE", "XKRX"):
        return f"{sym}.KS"
    if ccy == "CAD" or exkey in ("TSE", "VENTURE", "TSXV", "TSX", "CDGX"):
        return (
            f"{sym}.V" if exkey in ("VENTURE", "TSXV") else f"{sym}.TO"
        )
    if ccy == "USD" or exkey in (
        "SMART",
        "NYSE",
        "NASDAQ",
        "AMEX",
        "ARCA",
        "BATS",
        "ISLAND",
        "PSX",
        "DRCTEDGE",
    ):
        if exkey == "SHSE":
            return f"{sym}.SS"
        return sym
    return None


def _is_hist_timeout(err: BaseException) -> bool:
    """历史请求超时判定: ib_async 的 RequestTimeout 抛 TimeoutError."""
    name = type(err).__name__.lower()
    text = str(err).strip().lower()
    return "timeout" in name or "timed out" in text or "timeout" in text


def reset_history_fail() -> None:
    """清空历史K线超时熔断 (设置页重连 / 测试隔离用)."""
    global _hist_fail
    _hist_fail = None


def history_blocked() -> str | None:
    """历史K线熔断期内返回原因 (不建立连接), 否则 None."""
    hit = _hist_fail
    if hit is None:
        return None
    if time.time() >= hit[0]:
        reset_history_fail()
        return None
    return hit[1]


def _trip_history_fail(reason: str) -> None:
    global _hist_fail
    _hist_fail = (time.time() + _IBKR_HIST_FAIL_TTL, reason)


def _ibkr_daily_bars(ib, contract, start_d: date, end_d: date) -> list[dict]:
    """[start_d, end_d] 闭区间日K (dict 行, 按日期升序去重).

    IBKR 1 日K单次请求上限 365 D (超限拒单): 更长区间按窗口从 end 往回分块
    拉取后拼接, 5 年 (60 个月) 约 6 个请求。endDateTime 含当日 (传窗口末日
    23:59:59, 未给时区按 TWS 登录时区解释), 故每块回退 (窗口宽+1) 天。
    块内异常直接抛给调用方 (该代码整体回退默认源, 不返回半截区间冒充全量);
    连续空块达 _IBKR_HIST_EMPTY_GIVEUP 即停 (标的上市晚于区间起点)。
    """
    rows: list[dict] = []
    seen: set = set()
    empty_streak = 0
    window_end = end_d
    first = True
    while window_end >= start_d:
        if not first:
            time.sleep(_IBKR_HIST_PAUSE)
        first = False
        window_start = max(start_d, window_end - timedelta(days=_IBKR_MAX_HIST_DAYS - 1))
        days = (window_end - window_start).days + 1
        bars = ib.reqHistoricalData(
            contract,
            endDateTime=datetime(
                window_end.year, window_end.month, window_end.day, 23, 59, 59
            ),
            durationStr=f"{days} D",
            barSizeSetting="1 day",
            whatToShow="TRADES",
            useRTH=True,
        )
        if bars:
            empty_streak = 0
            for b in bars:
                # 日K 的 bar.date 已被 ib_async 解析为 date; 兜底 parse 兼容
                # 字符串/带时分秒形态, normalize 抹掉时区/时分秒差异再判重
                key = pd.to_datetime(b.date).normalize()
                if key in seen:
                    continue
                seen.add(key)
                rows.append(
                    {
                        "date": b.date,
                        "open": b.open,
                        "high": b.high,
                        "low": b.low,
                        "close": b.close,
                        "volume": getattr(b, "volume", 0) or 0,
                    }
                )
        else:
            empty_streak += 1
            if empty_streak >= _IBKR_HIST_EMPTY_GIVEUP:
                break
        window_end = window_start - timedelta(days=1)
    lo, hi = pd.Timestamp(start_d), pd.Timestamp(end_d)
    out = [r for r in rows if lo <= pd.to_datetime(r["date"]).normalize() <= hi]
    out.sort(key=lambda r: pd.to_datetime(r["date"]))
    return out


def get_history_ibkr(
    parsed: list[ParsedSymbol],
    months: int,
    cfg: dict | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> tuple[dict[str, pd.DataFrame], str | None]:
    import pandas as pd

    cfg = cfg or load_config()
    claimed = claimable(parsed, cfg)
    if not claimed:
        return {}, None
    with _io_lock:
        blocked = history_blocked()
        if blocked is not None:
            return {}, blocked
        ib = _get_client(cfg)
        if ib is None:
            reason = _unavailable[0] if _unavailable else "不可用"
            return {}, reason
        m = _ib_module()
        results: dict[str, pd.DataFrame] = {}
        first_err: str | None = None
        for p in claimed:
            spec = contract_spec(p, cfg.get("exchanges"))
            c = m.Contract()
            c.symbol = spec.symbol
            c.secType = "STK"
            c.exchange = spec.exchange
            c.currency = spec.currency
            if spec.trading_class:
                c.tradingClass = spec.trading_class
            try:
                qualified = ib.qualifyContracts(c)
                if not qualified:
                    continue
                # 显式区间优先; 否则按 months 回看至今 (months*31 与 orchestration
                # 给 yfinance/akshare 的口径一致, 保证同一窗口各源数据可比)
                if start_date:
                    start_d = date.fromisoformat(start_date)
                    end_d = (
                        date.fromisoformat(end_date) if end_date else date.today()
                    )
                else:
                    end_d = date.today()
                    start_d = end_d - timedelta(days=max(months, 1) * 31)
                rows = _ibkr_daily_bars(ib, qualified[0], start_d, end_d)
                if not rows:
                    continue
                # 与实时行情/持仓成本同口径: LSE 英镑柜台 (IBKR 报 GBP) 的日K
                # 也是便士价, 不 ÷100 会让 kline 与 quote 相差 100 倍。
                if _is_pence_quote(
                    p.yahoo, getattr(qualified[0], "currency", "")
                ):
                    for r in rows:
                        for key in ("open", "high", "low", "close"):
                            if r.get(key) is not None:
                                r[key] = r[key] / 100
                df = pd.DataFrame(rows)
                if not df.empty:
                    results[p.yahoo] = df
            except Exception as e:  # noqa: BLE001 - 单代码失败不拖垮整批
                # 记录首个失败原因, 避免全部落空时调用方拿到空结果却无 reason 可感知
                if first_err is None:
                    first_err = (
                        f"{p.yahoo}: {str(e).strip() or type(e).__name__}"
                    )
                if _is_hist_timeout(e):
                    # 超时几乎总是 Gateway 侧 HMDS 半死, 剩余代码也会各等 22s;
                    # 记冷却并立即收手, 让调用方马上回落默认源。
                    first_err = (
                        f"{first_err}; IBKR 历史数据请求超时 (Gateway HMDS 可能异常, "
                        "重启 IB Gateway 可恢复)"
                    )
                    _trip_history_fail(first_err)
                    break
                continue
        return results, first_err


#: IBKR IDEALPRO 没有在岸 CNY, CNY 对只挂牌离岸 CNH (USD.CNH/CNH.HKD 等)。
#: 组合展示按离岸价近似, 与 README「CFETS 中间价 vs CNH 细微差异」口径一致。
_FX_ALIASES = {"CNY": "CNH"}
#: 错误码: 200=合约不存在; 10089/354=行情未订阅; 162/10167/10168=数据包未订阅。
_FX_NO_CONTRACT_CODES = frozenset({200})
_FX_NO_DATA_CODES = frozenset({162, 354, 10089, 10167, 10168})
#: 失败冷却: 未订阅/无行情 10 分钟, 合约不存在 6 小时 (IDEALPRO 合约表基本静态)。
#: 没有冷却时, 每次页面渲染/保温轮询都会把每个币种重打一遍; 实测未订阅账户
#: 单对白等 0.3~3.9s 才回退 CFETS/Yahoo。
_FX_NO_DATA_TTL = 600.0
_FX_NO_CONTRACT_TTL = 6 * 3600.0
#: (src, dst) -> (冷却截止时间, 失败原因)
_fx_fail_until: dict[tuple[str, str], tuple[float, str]] = {}
_fx_fail_lock = threading.Lock()


def _fx_currency(code: str) -> str:
    c = (code or "").strip().upper()
    return _FX_ALIASES.get(c, c)


def _fx_price(t) -> float | None:
    """ticker → 正价格: 现价 → 最新价 → 收盘价 → 买一卖一中价."""
    try:
        price = _f(t.marketPrice())
    except Exception:  # noqa: BLE001 - SDK 版本差异/未就绪时方法可能抛错
        price = None
    if price is None or price <= 0:
        price = _f(getattr(t, "last", None))
    if price is None or price <= 0:
        price = _f(getattr(t, "close", None))
    if price is None or price <= 0:
        bid = _f(getattr(t, "bid", None))
        ask = _f(getattr(t, "ask", None))
        if bid is not None and ask is not None and bid > 0 and ask > 0:
            price = (bid + ask) / 2
    return price if price is not None and price > 0 else None


def _fx_quote(ib, m, sym: str, cur: str) -> tuple[float | None, str | None, str]:
    """sym→cur 即期汇率: 先直盘 sym.cur, 再反向 cur.sym 取倒数.

    返回 ``(rate, reason, status)``, status ∈ {ok, no_contract, no_data, error}。
    IDEALPRO 各货币对的挂牌方向是固定的 (有 USD.CNH 没有 CNH.USD), 只拼直盘
    会让一半口径 (CNY→USD、HKD→USD 等) 永远报「无合约」。
    """
    reasons: list[tuple[str, str]] = []
    for base, quote, invert in ((sym, cur, False), (cur, sym, True)):
        codes: list[int] = []

        def _on_error(
            reqId, errorCode, errorString, contract, _sink=codes, _b=base, _q=quote
        ):
            try:
                code = int(errorCode)
            except (TypeError, ValueError):
                return
            if code not in _FX_NO_CONTRACT_CODES and code not in _FX_NO_DATA_CODES:
                return
            # 多线程可能共用一条连接: 只收本货币对的错误, 避免把别的请求的
            # 「未订阅」记到当前币种头上。
            if contract is not None:
                c_sym = str(getattr(contract, "symbol", "")).upper()
                c_cur = str(getattr(contract, "currency", "")).upper()
                if (c_sym, c_cur) != (_b, _q):
                    return
            _sink.append(code)

        ib.errorEvent += _on_error
        try:
            c = m.Contract()
            c.symbol = base
            c.secType = "CASH"
            c.exchange = "IDEALPRO"
            c.currency = quote
            qualified = ib.qualifyContracts(c) or []
            contract = next((q for q in qualified if q is not None), None)
            if contract is None:
                if _FX_NO_DATA_CODES.intersection(codes):
                    reasons.append(("no_data", "未订阅外汇行情包 (Error 10089)"))
                else:
                    reasons.append(("no_contract", f"无 {base}.{quote} 合约"))
                continue
            tickers = ib.reqTickers(contract)
            price = _fx_price(tickers[0]) if tickers else None
            if price is None:
                if 10089 in codes:
                    reasons.append(("no_data", "未订阅外汇行情包 (Error 10089)"))
                elif _FX_NO_DATA_CODES.intersection(codes):
                    reasons.append(("no_data", f"{base}.{quote} 行情未订阅"))
                else:
                    reasons.append(("no_data", f"{base}.{quote} 无行情数据"))
                continue
            return (1.0 / price if invert else price), None, "ok"
        except Exception as e:  # noqa: BLE001 - 单方向失败仍可试另一方向
            reasons.append(("error", f"FX 获取失败: {e}"))
        finally:
            ib.errorEvent -= _on_error
    # 「未订阅」比某个方向没有合约更根本, 优先报它; 异常放最后 (可重试)。
    for status in ("no_data", "no_contract", "error"):
        for s, reason in reasons:
            if s == status:
                return None, reason, status
    return None, "FX 价格无效", "no_data"


def get_fx_rate_ibkr(
    src: str, dst: str, cfg: dict | None = None
) -> tuple[float | None, str | None]:
    src = (src or "").strip().upper()
    dst = (dst or "").strip().upper()
    if not src or not dst:
        return None, "币种为空"
    if src == dst:
        return 1.0, None
    key = (src, dst)
    with _fx_fail_lock:
        hit = _fx_fail_until.get(key)
    if hit is not None and time.time() < hit[0]:
        return None, hit[1]
    cfg = cfg or load_config()
    with _io_lock:
        ib = _get_client(cfg)
        if ib is None:
            reason = _unavailable[0] if _unavailable else "不可用"
            return None, reason
        m = _ib_module()
        a, b = _fx_currency(src), _fx_currency(dst)
        if a == b:
            return 1.0, None
        rate, reason, status = _fx_quote(ib, m, a, b)
        if rate is None and status != "no_data" and a != "USD" and b != "USD":
            # 交叉盘: 如 EUR/CNY = EUR/USD × USD/CNH (IDEALPRO 不挂牌所有直盘)。
            r1, why1, st1 = _fx_quote(ib, m, a, "USD")
            r2, why2, st2 = _fx_quote(ib, m, "USD", b)
            if r1 is not None and r2 is not None:
                rate, reason, status = r1 * r2, None, "ok"
            elif "no_data" in (st1, st2):
                status = "no_data"
                reason = why1 if st1 == "no_data" else why2
            elif "no_contract" in (st1, st2):
                status = "no_contract"
                reason = f"{a}/{b} 及经 USD 交叉均无合约"
        if rate is not None and math.isfinite(rate) and rate > 0:
            return rate, None
        if rate is not None:
            reason, status = "FX 价格无效", "no_data"
        reason = reason or "FX 不可用"
        if status in ("no_data", "no_contract"):
            ttl = _FX_NO_DATA_TTL if status == "no_data" else _FX_NO_CONTRACT_TTL
            with _fx_fail_lock:
                if len(_fx_fail_until) > 256:
                    _fx_fail_until.clear()
                _fx_fail_until[key] = (time.time() + ttl, reason)
        return None, reason


def fetch_positions(cfg: dict | None = None) -> list:
    """读取当前账户股票持仓.

    复用的长连接里 ``ib.positions()`` 只是连接建立时那份缓存, 用户之后在
    TWS/手机端调仓不会自动更新; 每次都重新 reqPositions 拉一份最新快照,
    避免 UI 长时间运行时导入到过期持仓。
    """
    cfg = cfg or load_config()
    with _io_lock:
        ib = _get_client(cfg)
        if ib is None:
            reason = _unavailable[0] if _unavailable else "不可用"
            raise RuntimeError(f"IBKR 不可用: {reason}")
        try:
            req = getattr(ib, "reqPositions", None)
            positions = req() if callable(req) else ib.positions()
        except Exception as e:  # noqa: BLE001 - 统一转可读错误
            detail = str(e).strip() or type(e).__name__
            raise RuntimeError(f"IBKR 持仓查询失败: {detail}") from e
        if positions is None:
            positions = ib.positions()
        return [
            pos
            for pos in positions
            if getattr(getattr(pos, "contract", None), "secType", "") == "STK"
        ]


def positions_to_rows(positions) -> tuple[list[dict], list[str]]:
    rows: list[dict] = []
    skipped: list[str] = []
    for pos in positions:
        c = getattr(pos, "contract", None)
        qty = float(getattr(pos, "position", 0) or 0)
        if qty == 0:
            continue
        raw = str(getattr(c, "symbol", "")).strip()
        ccy = str(getattr(c, "currency", "") or "")
        y = ibkr_to_yahoo(
            raw,
            getattr(c, "exchange", ""),
            getattr(c, "primaryExchange", ""),
            ccy,
        )
        if not y:
            skipped.append(
                f"{raw} ({getattr(c, 'exchange', '')}/{getattr(c, 'currency', '')})"
                " 无法映射为 Yahoo 代码"
            )
            continue
        # 退市/改码迁移 (symbol_migrations): 账户侧仍留着旧代码 (ERJ/BRFS/QD
        # 等 2025 年改码标的) 时, 不迁移会把死码写进 portfolio.json, 每轮快照
        # 报「行情缺失」且 append 合并反复带回来 (长桥持仓路径同口径)
        y_before = y
        y, mig = migrate_symbol(y)
        if mig and y == y_before:
            # 已退市且无接替码: 跳过并说明 (不能让死码入账)
            skipped.append(f"{raw} 已退市: {mig}")
            continue
        cost_currency_changed = False
        if mig:
            skipped.append(f"{raw} → {y} ({mig})")
            try:
                old_ccy = _parse_symbol(y_before).currency
                new_ccy = _parse_symbol(y).currency
            except ValueError:
                old_ccy = new_ccy = ccy
            if old_ccy.upper() != new_ccy.upper():
                cost_currency_changed = True
                skipped.append(
                    f"{raw} → {y} 为跨币种迁移 ({old_ccy}→{new_ccy}), "
                    "原账户成本不适用: 请手工核对成本/数量"
                )
        # 英股 (LSE 主板/AIM) 的 avgCost 与行情同为便士口径 (IBKR 对英镑柜台以
        # 便士报价而 currency 报 GBP, 见 _is_pence_quote): ÷100 折成英镑, 与
        # quote_from_ticker 及项目规范 (avg_cost 按当地货币英镑计) 对齐。
        # 不折算会把成本放大 100 倍, 盈亏率错到 -99%。.IL (IOB) 币种由 IBKR
        # 自报 (KAP.IL=USD), 按面值不折算。
        avg_cost = None
        if not cost_currency_changed:
            avg_cost = _f(getattr(pos, "avgCost", None))
            if avg_cost is not None and _is_pence_quote(y, ccy):
                avg_cost = avg_cost / 100
        rows.append(
            {
                "symbol": y,
                "type": type_for_symbol(y),
                "quantity": qty,
                # avgCost 缺失/None 时不落该键: 让 importer.merge_holdings 的
                # `if r.get("avg_cost") is not None` 守卫保留已手填/历史成本,
                # 否则 None→0.0 会把成本抹成 0 且盈亏率静默消失 (与长桥口径一致)
                **({"avg_cost": round(avg_cost, 6)} if avg_cost is not None else {}),
            }
        )
    return rows, skipped
