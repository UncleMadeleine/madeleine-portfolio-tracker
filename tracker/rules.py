"""阈值规则 (纯领域模块): 按指标基准 (现价/市净率/市值/TTM 股息率) 的两级上下限状态判定与距离.

无任何 I/O: 输入归一化阈值与指标现值, 输出状态与距离百分比, 便于离线单测。
位于顶层 (而非 services) 是因为 storage 的读写路径也要用 metric_for_entry;
保持 storage → rules 的同层依赖, 避免 storage 反向依赖用例层。
"""

from __future__ import annotations

import math
from collections.abc import Mapping

from .util import finite_float as _num

__all__ = [
    "METRIC_DIVIDEND_YIELD",
    "METRIC_MCAP",
    "METRIC_PB",
    "METRIC_PRICE",
    "STATUS_LOWER_1",
    "STATUS_LOWER_2",
    "STATUS_NO_DATA",
    "STATUS_RANK",
    "STATUS_UPPER_1",
    "STATUS_UPPER_2",
    "STATUS_WITHIN",
    "entry_book_value",
    "entry_dividend_yield",
    "entry_market_cap",
    "evaluate_thresholds",
    "metric_for_entry",
    "metric_value_for_quote",
    "parse_thresholds",
]

STATUS_UPPER_1 = "🟠 突破上限 I"
STATUS_UPPER_2 = "🔴 突破上限 II"
STATUS_LOWER_1 = "🟡 跌破下限 I"
STATUS_LOWER_2 = "🟢 跌破下限 II"
STATUS_WITHIN = "⚪ 区间内"

# 指标基准: price=现价 (默认) / pb=市净率 / mcap=市值 / dividend_yield=TTM 股息率。
# 阈值键两级共用, 按基准解释数值 (pb 为倍数, mcap 为当地货币绝对金额,
# dividend_yield 为百分数, 如 4.5 表示 4.5%)。
METRIC_PRICE = "price"
METRIC_PB = "pb"
METRIC_MCAP = "mcap"
METRIC_DIVIDEND_YIELD = "dividend_yield"
STATUS_NO_DATA = "⚫ 指标无数据"
_METRICS = (METRIC_PRICE, METRIC_PB, METRIC_MCAP, METRIC_DIVIDEND_YIELD)
# 兼容外部脚本/手写配置的别名; 归一后统一落到 dividend_yield
_METRIC_ALIASES = {
    "dividend_yield_ttm": METRIC_DIVIDEND_YIELD,
    "div_yield": METRIC_DIVIDEND_YIELD,
    "ttm_yield": METRIC_DIVIDEND_YIELD,
}

# 严重度排序 (与 evaluate_thresholds 判定顺序一致: II > I, 深跌破 > 浅跌破):
# 上限 II > 上限 I > 下限 II > 下限 I > 区间内
STATUS_RANK = {
    STATUS_UPPER_2: 1,
    STATUS_UPPER_1: 2,
    STATUS_LOWER_2: 3,
    STATUS_LOWER_1: 4,
    STATUS_WITHIN: 5,
    STATUS_NO_DATA: 6,
}

_THRESHOLD_KEYS = ("upper_1", "upper_2", "lower_1", "lower_2")
_PB_KEYS = ("pb", "price_to_book")  # 手写别名兼容
_MCAP_KEYS = ("mcap", "market_cap")  # 手写市值别名兼容
_DIVIDEND_KEYS = ("dividend_yield_ttm", "dividend_yield")  # 手写 TTM 股息率


def metric_for_entry(entry: dict) -> str:
    """条目 → 指标基准 (price/pb/mcap/dividend_yield); 非法值回退 price.

    手写覆盖键的推断只看「有效数值」: NaN/inf/非数字字符串 (如 data_editor
    空单元格产生的 NaN) 不能把基准悄悄切到 pb/mcap/股息率 —— 否则价格阈值
    会被当成其它指标比较, 每次评估都误报。
    """
    raw = entry.get("metric")
    if raw is None:
        for k in _PB_KEYS:  # 手写 pb (每股净资产) 视为 PB 基准条目
            if _num(entry.get(k)) is not None:
                return METRIC_PB
        for k in _MCAP_KEYS:  # 手写 mcap/market_cap (市值) 视为市值基准条目
            if _num(entry.get(k)) is not None:
                return METRIC_MCAP
        for k in _DIVIDEND_KEYS:  # 手写 TTM 股息率视为该指标条目
            if _num(entry.get(k)) is not None:
                return METRIC_DIVIDEND_YIELD
        return METRIC_PRICE
    s = str(raw).strip().lower()
    s = _METRIC_ALIASES.get(s, s)
    return s if s in _METRICS else METRIC_PRICE


def entry_book_value(entry: dict) -> float | None:
    """条目自带每股净资产 (pb / price_to_book 键, 用户手写, 优先于数据源)."""
    for k in _PB_KEYS:
        v = _num(entry.get(k))
        if v is not None:
            return v
    return None


def entry_market_cap(entry: dict) -> float | None:
    """条目自带总市值 (mcap / market_cap 键, 用户手写, 优先于数据源)."""
    for k in _MCAP_KEYS:
        v = _num(entry.get(k))
        if v is not None:
            return v
    return None


def entry_dividend_yield(entry: dict) -> float | None:
    """条目自带 TTM 股息率 (dividend_yield_ttm / dividend_yield 键, 百分数).

    手写值用于离线/数据源不可用时的降级, 优先级高于网络取数。
    """
    for k in _DIVIDEND_KEYS:
        v = _num(entry.get(k))
        if v is not None:
            return v
    return None


def parse_thresholds(entry: dict) -> dict[str, float | None]:
    """条目 → 归一化阈值 (非法/缺失为 None)."""
    return {k: _num(entry.get(k)) for k in _THRESHOLD_KEYS}


def evaluate_thresholds(
    thresholds: Mapping[str, float | None], price: float
) -> tuple[str, dict[str, float | None]]:
    """按两级上下限判定状态并计算距离 (%); 无阈值时返回 (STATUS_WITHIN, {}).

    判定顺序: 上限 II > 上限 I > 下限 II > 下限 I, 边界取等号 (含)。
    dist 仅包含已设置阈值对应的距离键, 调用方须用 .get() 安全访问。

    距离口径统一为「触发还需变动百分之几」: (阈值 / 现价 - 1) × 100。
    上限为正 = 还需上涨; 下限为负 = 还需下跌; 上限为负 / 下限为正 = 已越过
    (回落/回升至阈值所需的百分比)。
    """
    upper_1 = thresholds.get("upper_1")
    upper_2 = thresholds.get("upper_2")
    lower_1 = thresholds.get("lower_1")
    lower_2 = thresholds.get("lower_2")
    if upper_2 is not None and price >= upper_2:
        status = STATUS_UPPER_2
    elif upper_1 is not None and price >= upper_1:
        status = STATUS_UPPER_1
    elif lower_2 is not None and price <= lower_2:
        status = STATUS_LOWER_2
    elif lower_1 is not None and price <= lower_1:
        status = STATUS_LOWER_1
    else:
        status = STATUS_WITHIN
    dist: dict[str, float | None] = {}
    if upper_1 is not None and price > 0:
        dist["dist_upper_1_pct"] = (upper_1 / price - 1) * 100
    if upper_2 is not None and price > 0:
        dist["dist_upper_2_pct"] = (upper_2 / price - 1) * 100
    if lower_1 is not None and price > 0:
        dist["dist_lower_1_pct"] = (lower_1 / price - 1) * 100
    if lower_2 is not None and price > 0:
        dist["dist_lower_2_pct"] = (lower_2 / price - 1) * 100
    return status, dist


def metric_value_for_quote(metric: str, q) -> float | None:
    """Quote → 指标现值 (price→现价, pb→price/book_value, mcap→总市值); 缺数据 None.

    dividend_yield 不来自 Quote (行情源不提供股息率), 由 services.watchlist
    从估值/基本面数据源补充, 这里显式返回 None, 防止误落到价格分支。
    """
    if metric == METRIC_DIVIDEND_YIELD:
        return None
    if metric == METRIC_PB:
        bv = getattr(q, "book_value", None)
        if bv is None or not math.isfinite(bv) or bv <= 0:
            return None
        if q.price is None or not math.isfinite(q.price) or q.price <= 0:
            return None
        return q.price / bv
    if metric == METRIC_MCAP:
        mc = getattr(q, "market_cap", None)
        if mc is None or not math.isfinite(mc) or mc <= 0:
            return None
        return mc
    price = q.price
    if price is None or not math.isfinite(price) or price <= 0:
        return None
    return price


