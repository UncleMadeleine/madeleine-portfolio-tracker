"""K线 / 对比图 PNG 渲染 (Pillow 惰性导入, 不依赖 plotly/kaleido).

CLI 的 ``kline`` / ``index-kline`` / ``compare`` 在 ``--png`` 或 ``-o *.png``
时走这里: 直接按 OHLC DataFrame 绘制深色主题 PNG, 输出不依赖浏览器/无头
Chromium (kaleido 在离线/精简环境常常不可用)。plotly HTML 路径保持不变。

只做纯绘图, 不发网络请求; 依赖 Pillow (随 ``[ui]`` extra / requirements.txt
安装, 运行时惰性导入, 未装 Pillow 时只影响 PNG 导出, 不影响 import 与
``--json`` / HTML 路径)。
"""

from __future__ import annotations

import io
import math
from functools import lru_cache

import numpy as np
import pandas as pd

from .charting_core import (
    DEFAULT_MA,
    MA_PALETTE,
    PERIOD_LABELS,
    _price_precision,
    clean_ohlc,
    compute_ma,
    resample_ohlc,
    up_down_colors,
)

# 与页面/plotly 深色主题一致的配色
_BG = "#0a0a0f"
_PANEL = "#101118"
_GRID = "#1a1f2b"
_AXIS = "#242b3a"
_TEXT = "#e6edf3"
_MUTED = "#9aa4b2"
_REF = "#8b949e"

# 图表逻辑尺寸 (scale 后可得到高分辨率 PNG)
_DEFAULT_WIDTH = 1280
_DEFAULT_SCALE = 2

# 跨平台字体候选: 优先含中文的 CJK 字体, 覆盖指数标题里的中文名
_FONT_CANDIDATES = {
    False: (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
        "/usr/share/fonts/truetype/arphic/uming.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/arial.ttf",
    ),
    True: (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "C:/Windows/Fonts/msyhbd.ttc",
        "C:/Windows/Fonts/arialbd.ttf",
    ),
}


def _require_pillow():
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError as e:  # pragma: no cover - 依赖缺失时的可读报错
        raise ImportError(
            "PNG 导出需要 Pillow: 请安装 pillow "
            "(pip install pillow 或 pip install \"madeleine-tracker[ui]\")"
        ) from e
    return Image, ImageDraw, ImageFont


@lru_cache(maxsize=64)
def _font(size: int, bold: bool = False):
    _, _, ImageFont = _require_pillow()
    for path in _FONT_CANDIDATES[bold] + (
        _FONT_CANDIDATES[False] + _FONT_CANDIDATES[True]
    ):
        try:
            return ImageFont.truetype(path, size)
        except Exception:  # noqa: BLE001 - 字体缺失/损坏时继续换下一个候选
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # 旧版 Pillow 无 size 参数
        return ImageFont.load_default()


def _rgb(color: str) -> tuple[int, int, int]:
    h = str(color).lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _blend(fg: tuple[int, int, int], bg: tuple[int, int, int], alpha: float):
    a = max(0.0, min(1.0, float(alpha)))
    return tuple(int(round(f * a + b * (1.0 - a))) for f, b in zip(fg, bg))


def _fmt_num(v: float, digits: int) -> str:
    if v is None or not math.isfinite(float(v)):
        return "—"
    v = float(v)
    if abs(v) >= 1e9:
        return f"{v / 1e9:.2f}B"
    if abs(v) >= 1e6:
        return f"{v / 1e6:.2f}M"
    if abs(v) >= 1e4:
        return f"{v / 1e4:.2f}万"
    return f"{v:,.{digits}f}"


def _axis_digits(lo: float, hi: float) -> int:
    span = abs(hi - lo)
    if not math.isfinite(span) or span <= 0:
        span = max(abs(hi), abs(lo), 1.0) * 0.1
    try:
        exp = math.floor(math.log10(span))
    except ValueError:
        exp = 0
    return max(0, min(8, 2 - exp))


def _range_pad(values) -> tuple[float, float]:
    vals = [float(v) for v in values if v is not None and math.isfinite(float(v))]
    if not vals:
        return 0.0, 1.0
    lo, hi = min(vals), max(vals)
    if hi <= lo:
        pad = max(abs(hi) * 0.05, 1e-6)
    else:
        pad = (hi - lo) * 0.055
    return lo - pad, hi + pad


class _Painter:
    """逻辑坐标绘图封装 (按 scale 放大到设备像素, 统一圆角/线宽)."""

    def __init__(self, width: float, height: float, scale: float = 1.0):
        Image, ImageDraw, _ = _require_pillow()
        self.scale = float(scale)
        self.width = float(width)
        self.height = float(height)
        self.w = max(1, int(round(self.width * self.scale)))
        self.h = max(1, int(round(self.height * self.scale)))
        self.img = Image.new("RGB", (self.w, self.h), _rgb(_BG))
        self.draw = ImageDraw.Draw(self.img)

    def _pt(self, x: float, y: float) -> tuple[int, int]:
        return (
            int(round(float(x) * self.scale)),
            int(round(float(y) * self.scale)),
        )

    def _w(self, width: float) -> int:
        return max(1, int(round(float(width) * self.scale)))

    def line(self, points, fill, width: float = 1.0) -> None:
        pts = [self._pt(x, y) for x, y in points]
        if len(pts) < 2:
            return
        color = _rgb(fill) if isinstance(fill, str) else fill
        self.draw.line(pts, fill=color, width=self._w(width), joint="curve")

    def dashed_line(
        self,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        fill,
        width: float = 1.0,
        dash: float = 5.0,
        gap: float = 4.0,
    ) -> None:
        dx, dy = x1 - x0, y1 - y0
        length = math.hypot(dx, dy)
        if length <= 0:
            return
        ux, uy = dx / length, dy / length
        pos = 0.0
        while pos < length:
            end = min(length, pos + dash)
            self.line(
                [(x0 + ux * pos, y0 + uy * pos), (x0 + ux * end, y0 + uy * end)],
                fill,
                width,
            )
            pos = end + gap

    def rect(
        self,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        *,
        fill=None,
        outline=None,
        width: float = 1.0,
    ) -> None:
        left, top = self._pt(min(x0, x1), min(y0, y1))
        right, bottom = self._pt(max(x0, x1), max(y0, y1))
        if right <= left:
            right = left + 1
        if bottom <= top:
            bottom = top + 1
        f = _rgb(fill) if isinstance(fill, str) else fill
        o = _rgb(outline) if isinstance(outline, str) else outline
        self.draw.rectangle(
            [left, top, right, bottom],
            fill=f,
            outline=o,
            width=self._w(width) if outline is not None else 0,
        )

    def rounded_rect(
        self,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        *,
        fill=None,
        outline=None,
        width: float = 1.0,
        radius: float = 3.0,
    ) -> None:
        left, top = self._pt(min(x0, x1), min(y0, y1))
        right, bottom = self._pt(max(x0, x1), max(y0, y1))
        if right <= left or bottom <= top:
            return
        f = _rgb(fill) if isinstance(fill, str) else fill
        o = _rgb(outline) if isinstance(outline, str) else outline
        self.draw.rounded_rectangle(
            [left, top, right, bottom],
            radius=max(1, int(round(radius * self.scale))),
            fill=f,
            outline=o,
            width=self._w(width) if outline is not None else 0,
        )

    def text(
        self,
        x: float,
        y: float,
        text: str,
        *,
        size: float = 12.0,
        fill=_TEXT,
        bold: bool = False,
        anchor: str = "la",
    ) -> None:
        font = _font(max(1, int(round(size * self.scale))), bold)
        color = _rgb(fill) if isinstance(fill, str) else fill
        px, py = self._pt(x, y)
        self.draw.text((px, py), str(text), font=font, fill=color, anchor=anchor)

    def text_width(self, text: str, size: float = 12.0, bold: bool = False) -> float:
        font = _font(max(1, int(round(size * self.scale))), bold)
        try:
            return float(self.draw.textlength(str(text), font=font)) / self.scale
        except Exception:  # noqa: BLE001
            return len(str(text)) * size * 0.6

    def fit_text(
        self, text: str, max_width: float, size: float = 12.0, bold: bool = False
    ) -> str:
        s = str(text)
        if self.text_width(s, size, bold) <= max_width:
            return s
        suffix = "…"
        while len(s) > 1 and self.text_width(s + suffix, size, bold) > max_width:
            s = s[:-1]
        return s + suffix if s else suffix

    def save_png(self) -> bytes:
        buf = io.BytesIO()
        self.img.save(buf, format="PNG", optimize=True)
        return buf.getvalue()


def _draw_header(
    p: _Painter,
    *,
    title: str,
    subtitle: str,
    legend: list[tuple[str, str]] | None = None,
    width: float,
    left: float = 18.0,
) -> None:
    p.text(left, 12, p.fit_text(title, width - left - 18, 17, True), size=17, bold=True)
    if subtitle:
        p.text(left, 38, p.fit_text(subtitle, width - left - 18, 11), size=11, fill=_MUTED)
    if legend:
        x = left
        y = 40.0
        if subtitle:
            # 副标题与 MA 图例同一行: 副标题占一段后用分隔点隔开
            x = left + min(
                p.text_width(subtitle, 11) + 16, width - left - 60
            )
        for name, color in legend:
            label = str(name)
            need = p.text_width(label, 10) + 18
            if x + need > width - 12:
                break
            p.line([(x, y + 7), (x + 10, y + 7)], color, 2.0)
            p.text(x + 13, y, label, size=10, fill=_MUTED)
            x += need + 8


def _draw_y_grid(
    p: _Painter,
    *,
    x0: float,
    x1: float,
    y_top: float,
    y_bottom: float,
    lo: float,
    hi: float,
    label_side: str = "right",
    draw_labels: bool = True,
    ticks: int = 5,
) -> None:
    span = hi - lo
    if span <= 0 or not math.isfinite(span):
        return
    digits = _axis_digits(lo, hi)
    for i in range(ticks + 1):
        frac = i / ticks
        val = lo + span * frac
        y = y_bottom - frac * (y_bottom - y_top)
        p.line([(x0, y), (x1, y)], _GRID, 1.0)
        if draw_labels:
            label = _fmt_num(val, digits)
            if label_side == "right":
                p.text(x1 + 6, y, label, size=10, fill=_MUTED, anchor="lm")
            else:
                p.text(x0 - 6, y, label, size=10, fill=_MUTED, anchor="rm")
    p.line([(x0, y_top), (x0, y_bottom)], _AXIS, 1.0)
    p.line([(x1, y_top), (x1, y_bottom)], _AXIS, 1.0)
    p.line([(x0, y_bottom), (x1, y_bottom)], _AXIS, 1.0)


def _draw_x_labels(
    p: _Painter,
    *,
    x0: float,
    x1: float,
    y_bottom: float,
    dates: pd.Series,
    height: float,
) -> None:
    n = len(dates)
    if n <= 0:
        return
    if n <= 6:
        idxs = list(range(n))
    else:
        idxs = sorted({0, n // 4, n // 2, (3 * n) // 4, n - 1})
    slot = (x1 - x0) / max(n, 1)
    for idx in idxs:
        if idx < 0 or idx >= n:
            continue
        x = x0 + (idx + 0.5) * slot
        label = pd.Timestamp(dates.iloc[idx]).strftime("%Y-%m-%d")
        if idx == idxs[0]:
            anchor, tx = "la", max(x0, x - 24)
        elif idx == idxs[-1]:
            anchor, tx = "ra", min(x1, x + 24)
        else:
            anchor, tx = "ma", x
        p.line([(x, y_bottom), (x, y_bottom + 3)], _AXIS, 1.0)
        p.text(tx, min(y_bottom + 7, height - 14), label, size=9, fill=_MUTED, anchor=anchor)


def _nice_ratio(values) -> list[float]:
    vals = [
        float(v)
        for v in values
        if v is not None and np.isfinite(float(v))
    ]
    return vals


def _split_finite(xs: list[float], ys: list[float]):
    """把含 NaN 的折线拆成若干连续段 (避免把跳空连成直线)."""
    seg: list[tuple[float, float]] = []
    out: list[list[tuple[float, float]]] = []
    for x, y in zip(xs, ys):
        if y is None or not math.isfinite(float(y)):
            if len(seg) >= 2:
                out.append(seg)
            seg = []
            continue
        seg.append((x, float(y)))
    if len(seg) >= 2:
        out.append(seg)
    elif len(seg) == 1 and not out:
        out.append(seg)
    return out


def candlestick_png(
    df: pd.DataFrame,
    symbol: str,
    currency: str | None = None,
    mas=DEFAULT_MA,
    show_volume: bool = True,
    green_up: bool = False,
    period: str = "daily",
    title: str | None = None,
    height: int = 680,
    width: int = _DEFAULT_WIDTH,
    scale: float = _DEFAULT_SCALE,
    allow_nonpositive: bool = False,
    reference: float | None = None,
    reference_label: str | None = None,
) -> bytes:
    """把 OHLC DataFrame 渲染成深色主题蜡烛图 PNG 字节.

    参数语义与 ``build_candlestick_fig`` 对齐 (成交量/均线/周期/非正数/参考线),
    差异只是直接输出 PNG 字节, 不构建 Plotly Figure。
    """
    df = clean_ohlc(df, allow_nonpositive=allow_nonpositive)
    if df.empty:
        raise ValueError(f"{symbol}: 无有效K线数据")

    height = max(260.0, float(height))
    width = max(640.0, float(width))
    p = _Painter(width, height, scale)
    up_hex, down_hex = up_down_colors(green_up)
    up, down = _rgb(up_hex), _rgb(down_hex)
    bg = _rgb(_BG)

    if title is None:
        title = f"{symbol} · {PERIOD_LABELS.get(period, '日K')}" + (
            f" · {currency}" if currency else ""
        )

    med = float(df["close"].median())
    prec = _price_precision(med)
    fmt = f".{max(2, min(10, prec))}f"

    # 标题/副标题/MA 图例
    last = df.iloc[-1]
    subtitle = (
        f"O {float(last['open']):{fmt}}  "
        f"H {float(last['high']):{fmt}}  "
        f"L {float(last['low']):{fmt}}  "
        f"C {float(last['close']):{fmt}}"
    )
    ma_map = compute_ma(df, mas)
    legend: list[tuple[str, str]] = []
    for i, (n, srs) in enumerate(ma_map.items()):
        vals = srs.dropna()
        if vals.empty:
            continue
        last_ma = float(vals.iloc[-1])
        legend.append((f"MA{n} {last_ma:{fmt}}", MA_PALETTE[i % len(MA_PALETTE)]))
    _draw_header(
        p,
        title=title,
        subtitle=subtitle,
        legend=legend,
        width=width,
    )

    # 布局
    x0 = 18.0
    x1 = width - 76.0
    y_top = 64.0
    y_bottom = height - 30.0
    vol = (
        df["volume"].astype(float).fillna(0.0).clip(lower=0.0)
        if "volume" in df
        else pd.Series(0.0, index=df.index)
    )
    has_volume = bool(show_volume and len(vol) and float(vol.max()) > 0)
    if has_volume:
        plot_h = y_bottom - y_top
        main_bottom = y_top + plot_h * 0.74
        vol_top = main_bottom + 12.0
        vol_bottom = y_bottom
    else:
        main_bottom = y_bottom
        vol_top = vol_bottom = y_bottom

    # 价格范围 (蜡烛 + 均线 + 最新价 + 参考线)
    price_vals: list[float] = []
    price_vals.extend(df["high"].astype(float).tolist())
    price_vals.extend(df["low"].astype(float).tolist())
    for srs in ma_map.values():
        price_vals.extend(srs.dropna().astype(float).tolist())
    if reference is not None and math.isfinite(float(reference)):
        price_vals.append(float(reference))
    lo, hi = _range_pad(price_vals)
    span = hi - lo if hi > lo else 1.0

    def py(v: float) -> float:
        return main_bottom - (float(v) - lo) / span * (main_bottom - y_top)

    _draw_y_grid(
        p,
        x0=x0,
        x1=x1,
        y_top=y_top,
        y_bottom=main_bottom,
        lo=lo,
        hi=hi,
        label_side="right",
        ticks=5,
    )

    n = len(df)
    slot = (x1 - x0) / max(n, 1)
    cx = [x0 + (i + 0.5) * slot for i in range(n)]
    body_w = max(1.0, min(slot * 0.66, 12.0))
    line_w = 1.0 if n <= 320 else max(0.6, 1.0 * 320 / n)
    opens = df["open"].astype(float).tolist()
    highs = df["high"].astype(float).tolist()
    lows = df["low"].astype(float).tolist()
    closes = df["close"].astype(float).tolist()

    # 蜡烛
    for i in range(n):
        color = up if closes[i] >= opens[i] else down
        x = cx[i]
        p.line([(x, py(highs[i])), (x, py(lows[i]))], color, line_w)
        y_open, y_close = py(opens[i]), py(closes[i])
        top, bottom = min(y_open, y_close), max(y_open, y_close)
        if bottom - top < 1.0:
            p.line([(x - body_w / 2, (top + bottom) / 2), (x + body_w / 2, (top + bottom) / 2)], color, 1.0)
        else:
            p.rect(
                x - body_w / 2,
                top,
                x + body_w / 2,
                bottom,
                fill=color,
                outline=color,
                width=1.0,
            )

    # 均线
    dates = df["date"]
    for i, (_, srs) in enumerate(ma_map.items()):
        color = MA_PALETTE[i % len(MA_PALETTE)]
        ys = [
            None if pd.isna(v) or not math.isfinite(float(v)) else py(float(v))
            for v in srs.tolist()
        ]
        for seg in _split_finite(cx, ys):
            if len(seg) == 1:
                x, y = seg[0]
                p.rect(x - 1, y - 1, x + 1, y + 1, fill=color, outline=color)
            else:
                p.line(seg, color, 1.7)

    # 成交量副图
    if has_volume:
        vmax = float(vol.max())
        vol_top_color = _blend(up, bg, 0.55)
        vol_down_color = _blend(down, bg, 0.55)
        p.line([(x0, vol_top), (x1, vol_top)], _GRID, 1.0)
        p.line([(x0, vol_top), (x0, vol_bottom)], _AXIS, 1.0)
        p.line([(x1, vol_top), (x1, vol_bottom)], _AXIS, 1.0)
        p.line([(x0, vol_bottom), (x1, vol_bottom)], _AXIS, 1.0)
        for i in range(n):
            v = float(vol.iloc[i])
            if v <= 0:
                continue
            h = max(1.0, v / vmax * (vol_bottom - vol_top - 2.0))
            color = vol_top_color if closes[i] >= opens[i] else vol_down_color
            p.rect(
                cx[i] - body_w / 2,
                vol_bottom - h,
                cx[i] + body_w / 2,
                vol_bottom,
                fill=color,
                outline=color,
            )
        p.text(x1, vol_top - 12, "量", size=9, fill=_MUTED, anchor="ra")

    # 参考线 (倒挂分界/股债平衡线等)
    if reference is not None and math.isfinite(float(reference)):
        y_ref = py(float(reference))
        p.dashed_line(x0, y_ref, x1, y_ref, _REF, 1.0, dash=6, gap=4)
        if reference_label:
            p.text(
                x0 + 4,
                max(y_top + 10, y_ref - 8),
                str(reference_label),
                size=9,
                fill=_MUTED,
            )

    # 最新价水平虚线 + 右侧标签
    last_close = closes[-1]
    y_last = py(last_close)
    p.dashed_line(x0, y_last, x1, y_last, "#69717f", 1.0, dash=4, gap=3)
    prev_close = closes[-2] if n > 1 else opens[-1]
    arrow = "▲" if last_close >= prev_close else "▼"
    badge = f"{arrow} {last_close:{fmt}}"
    bw = p.text_width(badge, 10, True) + 12
    bx = min(x1 + 4, width - bw - 4)
    by = min(max(y_last, y_top + 12), main_bottom - 12)
    p.rounded_rect(
        bx,
        by - 9,
        bx + bw,
        by + 9,
        fill="#1c2330",
        outline="#303a4d",
        width=1.0,
        radius=3.0,
    )
    p.text(bx + bw / 2, by, badge, size=10, fill=_TEXT, bold=True, anchor="mm")

    _draw_x_labels(
        p,
        x0=x0,
        x1=x1,
        y_bottom=y_bottom,
        dates=dates,
        height=height,
    )
    return p.save_png()


def _naive_datetime(values) -> pd.Series:
    """日期序列转 naive datetime (跨市场 tz-aware/naive 混用不炸 min/max)."""
    s = pd.to_datetime(values, errors="coerce")
    if isinstance(s, pd.Series):
        if getattr(s.dt, "tz", None) is not None:
            s = s.dt.tz_localize(None)
        return s
    if getattr(s, "tz", None) is not None:
        s = s.tz_localize(None)
    return pd.Series(s)


def compare_png(
    frames: dict[str, pd.DataFrame],
    *,
    period: str = "daily",
    raw: bool = False,
    metric: str = "price",
    ratio: dict | None = None,
    title: str = "",
    y_title: str = "",
    height: int = 560,
    width: int = _DEFAULT_WIDTH,
    scale: float = _DEFAULT_SCALE,
) -> bytes:
    """多股走势/市值对比折线 PNG (对齐 CLI compare 的 plotly HTML 口径).

    frames: {code: OHLC DataFrame}; raw=False 归一化起点=100; raw=True 原值
    (mcap 模式下用亿单位); ratio: build_ratio_series 的 payload (可选, 叠加
    左侧独立纵轴)。只画折线/比例线, 不发网络请求。
    """
    if not frames:
        raise ValueError("无对比数据")
    height = max(240.0, float(height))
    width = max(640.0, float(width))
    p = _Painter(width, height, scale)

    palette = (
        "#00d4ff",
        "#bf5af2",
        "#ff9f0a",
        "#32d74b",
        "#ff453a",
        "#7c6cff",
        "#f7d774",
        "#94a3b8",
    )
    series: list[dict] = []
    for i, (code, df) in enumerate(frames.items()):
        d = resample_ohlc(df, period) if period != "daily" else df
        d = clean_ohlc(d)
        if d.empty:
            continue
        x = _naive_datetime(d["date"])
        y = d["close"].astype(float)
        if not raw:
            first = float(y.iloc[0]) if len(y) else 0.0
            y = y / first * 100.0 if first else y * 0.0
        elif metric == "mcap":
            y = y / 1e8
        series.append({"name": code, "color": palette[i % len(palette)], "x": x, "y": y})
    if not series:
        raise ValueError("无有效对比K线数据")

    ratio_series = None
    if ratio and ratio.get("data"):
        rd = ratio["data"]
        ratio_series = {
            "name": ratio.get("name") or "ratio",
            "color": ratio.get("color") or "#ff5da2",
            "x": _naive_datetime([pt["time"] for pt in rd]),
            "y": [float(pt["value"]) for pt in rd],
            "mean": ratio.get("mean"),
        }

    all_x = [x for s in series for x in s["x"]]
    if ratio_series:
        all_x.extend(ratio_series["x"].tolist())
    tmin = min(all_x)
    tmax = max(all_x)
    if tmax <= tmin:
        tmax = tmin + pd.Timedelta(days=1)
    tspan = (tmax - tmin).total_seconds() or 1.0

    ratio_on_left = ratio_series is not None
    x0 = 62.0 if ratio_on_left else 18.0
    x1 = width - 76.0
    y_top = 64.0
    y_bottom = height - 30.0

    all_y = [float(v) for s in series for v in s["y"] if np.isfinite(float(v))]
    lo, hi = _range_pad(all_y)
    span = hi - lo if hi > lo else 1.0

    def py(v: float) -> float:
        return y_bottom - (float(v) - lo) / span * (y_bottom - y_top)

    _draw_y_grid(
        p,
        x0=x0,
        x1=x1,
        y_top=y_top,
        y_bottom=y_bottom,
        lo=lo,
        hi=hi,
        label_side="right",
        ticks=5,
    )

    def px(t) -> float:
        ts = pd.Timestamp(t)
        return x0 + float((ts - tmin).total_seconds()) / tspan * (x1 - x0)

    # 对比折线
    for s in series:
        xs = [px(t) for t in s["x"]]
        ys = [
            py(float(v)) if np.isfinite(float(v)) else None
            for v in s["y"].tolist()
        ]
        for seg in _split_finite(xs, ys):
            if len(seg) == 1:
                x, y = seg[0]
                p.rect(x - 1, y - 1, x + 1, y + 1, fill=s["color"], outline=s["color"])
            else:
                p.line(seg, s["color"], 2.0)

    # 比例线 (左侧独立纵轴)
    if ratio_series:
        rvals = _nice_ratio(ratio_series["y"])
        if ratio_series.get("mean") is not None:
            try:
                rvals.append(float(ratio_series["mean"]))
            except (TypeError, ValueError):
                pass
        rlo, rhi = _range_pad(rvals)
        rspan = rhi - rlo if rhi > rlo else 1.0

        def rpy(v: float) -> float:
            return y_bottom - (float(v) - rlo) / rspan * (y_bottom - y_top)

        xs = [px(t) for t in ratio_series["x"]]
        ys = [
            rpy(float(v)) if np.isfinite(float(v)) else None
            for v in ratio_series["y"]
        ]
        for seg in _split_finite(xs, ys):
            p.line(seg, ratio_series["color"], 2.0)
        mean = ratio_series.get("mean")
        if mean is not None and math.isfinite(float(mean)):
            ym = rpy(float(mean))
            p.dashed_line(x0, ym, x1, ym, _REF, 1.0, dash=4, gap=3)
        rdigits = _axis_digits(rlo, rhi)
        for i in range(6):
            frac = i / 5
            val = rlo + rspan * frac
            y = y_bottom - frac * (y_bottom - y_top)
            p.text(x0 - 6, y, _fmt_num(val, rdigits), size=10, fill=_MUTED, anchor="rm")

    # 标题 + 图例
    subtitle = str(y_title or "").strip()
    legend = [(s["name"], s["color"]) for s in series]
    if ratio_series:
        legend.append((ratio_series["name"], ratio_series["color"]))
    _draw_header(
        p,
        title=str(title or "对比"),
        subtitle=subtitle,
        legend=legend,
        width=width,
        left=18.0,
    )
    # 日期标签 (用主序列或全部中的日期刻度位置: 用 tmin/tmax 等间隔 5 个)
    labels = pd.Series(
        [
            tmin + (tmax - tmin) * (i / 4)
            for i in range(5)
        ]
    )
    slot = (x1 - x0) / max(len(labels), 1)
    for i in range(len(labels)):
        x = x0 + (i + 0.5) * slot
        label = pd.Timestamp(labels.iloc[i]).strftime("%Y-%m-%d")
        anchor = "la" if i == 0 else ("ra" if i == len(labels) - 1 else "ma")
        tx = max(x0, x - 24) if i == 0 else (min(x1, x + 24) if i == len(labels) - 1 else x)
        p.line([(x, y_bottom), (x, y_bottom + 3)], _AXIS, 1.0)
        p.text(tx, min(y_bottom + 7, height - 14), label, size=9, fill=_MUTED, anchor=anchor)
    return p.save_png()
