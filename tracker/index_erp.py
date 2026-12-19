"""现成的股债性价比 / 股票风险溢价 (ERP) 序列.

与 ``index_ratios`` 的“两条腿自己相除”不同, 本模块收录的是**数据源直接给出
结果**的 ERP 序列, 取回来就是一条点位曲线 (平K线), 不需要本地拼装:

- ``IX.CSI300_ERP``  乐咕乐股沪深300股债利差 (日频): API 的 ``peSpread``
  是小数口径 (0.0631 = 6.31 个百分点), 由 :mod:`tracker.providers.index`
  的 ``_lg_erp_history`` 乘 100 转成百分点。
- ``IX.SP500_ERP``   eco3min 标普500 ERP (月频): CSV 的
  ``equity_risk_premium`` 已是百分点, 口径为盈利收益率减 10Y 美债收益率。

两条序列都可为 0 或负值 (美股 2023 年后长期为负), 与 FRED 倒挂利差一样需要
``allow_nonpositive`` 放行; 目录条目的 ``erp`` 字段同时用作负值开关和源路由。

同 ``index_overlays.OAS_PRESETS`` 一样, 这里只维护预设与取数契约; 计算/对齐/
精度统一由 ``index_overlays.build_series_overlay`` 处理。
"""

from __future__ import annotations

from dataclasses import dataclass

from .symbols import INDEX_CATALOG
from .util import lookup_key


@dataclass(frozen=True)
class ErpPreset:
    """一个可直接叠加/查询的现成 ERP 序列预设."""

    key: str
    symbol: str
    label: str
    color: str
    source: str
    unit: str = "%"
    precision: int = 2


ERP_PRESETS: tuple[ErpPreset, ...] = (
    ErpPreset(
        key="csi300_erp",
        symbol="IX.CSI300_ERP",
        label="沪深300股债利差 (ERP)",
        color="#b39ddb",
        source="legulegu",
    ),
    ErpPreset(
        key="sp500_erp",
        symbol="IX.SP500_ERP",
        label="标普500股权风险溢价 (ERP)",
        color="#aed581",
        source="eco3min",
    ),
)

PRESET_BY_KEY: dict[str, ErpPreset] = {p.key: p for p in ERP_PRESETS}
PRESET_BY_SYMBOL: dict[str, ErpPreset] = {p.symbol: p for p in ERP_PRESETS}
PRESET_BY_LABEL: dict[str, ErpPreset] = {p.label: p for p in ERP_PRESETS}


def preset_for_label(label: str) -> ErpPreset | None:
    """下拉框展示名 → 预设; 「无」/其它叠加标签返回 None."""
    return lookup_key(PRESET_BY_LABEL, label)


def preset_for_index(symbol: str) -> ErpPreset | None:
    """指数代码 (IX.CSI300_ERP 等) → 预设; 其它指数返回 None."""
    return lookup_key(PRESET_BY_SYMBOL, symbol, upper=True)


def overlay_labels() -> list[str]:
    """叠加指标下拉选项中的 ERP 部分."""
    return [p.label for p in ERP_PRESETS]


def _validate_presets() -> None:
    """导入时自检: 目录项必须存在且 ``erp`` 字段回指预设 key.

    预设写错 (目录改名/删条目) 应在开发阶段直接暴露, 不能等页面取数时报
    「未收录的指数代码」; 标签重名会让 st.selectbox 出现重复项。
    """
    for p in ERP_PRESETS:
        entry = INDEX_CATALOG.get(p.symbol[3:])
        if entry is None:
            raise ValueError(f"ERP 预设 {p.key} 引用了未收录指数: {p.symbol}")
        if entry.get("erp") != p.key:
            raise ValueError(f"ERP 指数 {p.symbol} 的 erp 字段必须为 {p.key}")
        if entry.get("currency") != "%":
            raise ValueError(f"ERP 指数 {p.symbol} 的 currency 必须为 %")
    labels = overlay_labels()
    if len(labels) != len(set(labels)):
        raise ValueError("ERP 叠加标签存在重名")


_validate_presets()
