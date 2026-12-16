"""kline / index-kline 子命令共用的终端摘要、JSON 与 HTML/PNG 输出."""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

from .. import charting
from ._common import (
    _finish_with_error,
    _print_json,
    _records,
    atomic_write_bytes,
    atomic_write_text,
)


def output_is_png(args) -> bool:
    """CLI 图表输出是否为 PNG: --png 显式开关或 -o 以 .png 结尾."""
    if getattr(args, "png", False):
        return True
    out = getattr(args, "output", None)
    return bool(out) and str(out).lower().endswith(".png")


def _fmt_vol(v) -> str:
    """成交量格式化 (亿/万单位)."""
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "—"
    for unit, div in (("亿", 1e8), ("万", 1e4)):
        if v >= div:
            return f"{v / div:.2f}{unit}"
    return f"{v:,.0f}"


def output_kline(
    args,
    p,
    df: pd.DataFrame,
    *,
    heading: str,
    title: str,
    currency: str | None,
    show_volume: bool,
    summary_volume: bool,
    output_prefix: str,
    noun: str,
    warn_prefix: str,
    extra_json: dict | None = None,
    default_dir,
    resolved_period: str | None = None,
    file_stem: str | None = None,
    json_round: int = 6,
    allow_nonpositive: bool = False,
    reference: float | None = None,
    reference_label: str | None = None,
) -> None:
    """统一处理周期降级、摘要、JSON、HTML/PNG 写出与浏览器打开.

    调用方只负责解析代码并取到 df; 两个 CLI 的输出格式与错误口径保持一致。

    resolved_period: 调用方已确定生效周期 (如比值K线需取两标的中较粗的
        原生粒度), 传入后不再按 df 推断, 也不再重复重采样。
    file_stem: 默认文件名中的代码部分 (默认 p.yahoo, 点号转下划线);
        比值K线传入「分子_分母」避免覆盖单只 K 线的 HTML/PNG。
    allow_nonpositive: 允许 0/负值 (利率与利差序列, 如 10Y-2Y 倒挂为负)。
    reference / reference_label: 主图水平参考线 (如利差的 0 倒挂分界)。
    """
    if resolved_period is not None:
        period = resolved_period
    else:
        period = charting.resolve_period(df, args.period)
        if period != args.period:
            print(
                f"ℹ {warn_prefix}: 数据源为{charting.PERIOD_LABELS[period]}, "
                f"{charting.PERIOD_LABELS[args.period]}不可用 — 已按"
                f"{charting.PERIOD_LABELS[period]}展示",
                file=sys.stderr,
            )
        if period != "daily":
            df = charting.resample_ohlc(df, period, allow_nonpositive=allow_nonpositive)
    if df.empty:
        _finish_with_error(f"{p.yahoo}: 无有效K线数据")

    mas = charting.parse_ma_periods(args.ma)
    summary = charting.summarize_ohlc(df, mas, allow_nonpositive=allow_nonpositive)
    if args.json:
        recs = df.copy()
        recs["date"] = recs["date"].dt.strftime("%Y-%m-%d")
        payload = {
            "symbol": p.yahoo,
            **(extra_json or {}),
            "currency": currency if currency is not None else p.currency,
            "period": period,
            "months": args.months,
            "bars": len(df),
            "summary": summary,
            # _records 把 NaN/NaT 转 None: json.dumps 默认会输出裸 NaN,
            # 不是合法 JSON (history 子命令同款处理)
            "data": _records(recs.round(json_round)),
        }
        _print_json(payload)
        return

    period_label = charting.PERIOD_LABELS.get(period, period)
    # 精度随价格量级 (summarize_ohlc 已按收盘价中位数计算): 固定 3 位会把
    # SHIB/PEPE 这类 ~1e-5 的价格显示成 0.000。
    prec = int(summary.get("precision", 3))
    print(f"\n=== {heading} · {period_label} · 近 {args.months} 个月"
          f" ({summary['bars']} 根) ===")
    chg = (
        f" ({summary['change_pct']:+.2f}%)"
        if summary["change_pct"] is not None
        else ""
    )
    print(
        f"区间: {summary['first_date']} → {summary['last_date']}"
        f"  · 收 {summary['first_close']:,.{prec}f}"
        f" → {summary['last_close']:,.{prec}f}{chg}"
    )
    vol = f"  量 {_fmt_vol(summary['last_volume'])}" if summary_volume else ""
    print(
        f"最新 {summary['last_date']}: 开 {summary['last_open']:,.{prec}f}"
        f"  高 {summary['last_high']:,.{prec}f}"
        f"  低 {summary['last_low']:,.{prec}f}"
        f"  收 {summary['last_close']:,.{prec}f}{vol}"
    )
    if summary["ma"]:
        parts = [
            f"MA{n[2:]} {v:,.{prec}f}" if v is not None else f"MA{n[2:]} —"
            for n, v in summary["ma"].items()
        ]
        print("均线: " + "  ".join(parts))
    print(
        f"区间最高 {summary['period_high']:,.{prec}f}"
        f" ({summary['period_high_date']})"
        f"  · 最低 {summary['period_low']:,.{prec}f}"
        f" ({summary['period_low_date']})"
    )

    stem = file_stem or p.yahoo.replace(".", "_")
    png = output_is_png(args)
    ext = "png" if png else "html"
    out = (
        Path(args.output)
        if args.output
        else default_dir / f"{output_prefix}_{stem}.{ext}"
    )
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        if out.is_dir():
            _finish_with_error(f"输出路径是一个目录, 请指定文件: {out}")
        if png:
            try:
                payload = charting.candlestick_png(
                    df,
                    title,
                    currency=currency,
                    mas=mas,
                    show_volume=show_volume,
                    period=period,
                    allow_nonpositive=allow_nonpositive,
                    reference=reference,
                    reference_label=reference_label,
                )
            except ImportError as e:
                _finish_with_error(str(e))
            atomic_write_bytes(out, payload)
        else:
            fig = charting.build_candlestick_fig(
                df,
                title,
                currency=currency,
                mas=mas,
                show_volume=show_volume,
                period=period,
                allow_nonpositive=allow_nonpositive,
                reference=reference,
                reference_label=reference_label,
            )
            atomic_write_text(out, charting.fig_to_html(fig))
    except OSError as e:
        _finish_with_error(f"{noun}写入失败: {out} ({e})")
    kind = " (PNG)" if png else ""
    print(f"\n✅ {noun}{kind}已生成: {out}")
    if args.open_browser:
        import webbrowser

        webbrowser.open(out.resolve().as_uri())
        print("已在浏览器中打开。")
