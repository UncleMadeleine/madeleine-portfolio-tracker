"""宏观/风险指数 provider: 独立代码规范 (IX.<KEY>), 与股票数据源不混用.

代码目录见 tracker.symbols.INDEX_CATALOG (IX.DXY 美元指数 / IX.VIX 恐慌指数 /
IX.CSI300 沪深 300 ...)。源链:
- 中国指数: akshare 新浪源优先 (与 A 股域数据源惯例一致) → yfinance 兜底
- 其它指数: yfinance 为主源, 目录中带 ak 代码的走 akshare 新浪源兜底

指数无实时行情需求 (不参与持仓/自选聚合), 仅提供历史 K 线; 新增数据源 =
追加一个 _xxx_history 函数并插入 history_sources 源链。
中国水泥网 (IX.CEMPI 等, 目录条目带 ccement 字段): 前端 AJAX 接口免登录,
仅全国口径; 区域分解与水泥大数据中心需会员, 不接入。
恒生指数公司 (港股组 12 指数 + IX.HSAHP, 目录条目带 hsi 字段): 官网公开 API
零鉴权, 固定滚动约 5 年日收盘, 无开高低 (平K线, 官网图表亦只画收盘线);
Yahoo 对港股指数仅 ^HSI/^HSCE 有数据, 为保持全组收盘口径一致不接兜底。
商品期货 (IX.AU/AG/JD/M/A/B/LH/LC 等, 目录条目带 futures 字段): akshare
futures_main_sina 新浪主力连续 (如 AU0=黄金, LC0=碳酸锂), 返回全量历史后本地
切片; 主力连续含换月跳空 (新浪标准构造), 单合约历史可改用 futures_zh_daily_sina
(未接入)。
Cameco 官网铀价 (IX.URANIUM/URANIUM_LT, 目录条目带 cameco 字段): 服务端渲染的
月度表格 (UxC + TradeTech 月末行业均价), 免登录但只有月频且无开高低 → 平K线;
页面改版由解析异常显式报错兜住, 无第二数据源。
派生比率指数 (IX.GOLDSILVER/GOLDOIL, 目录条目带 ratio 字段): 没有独立行情源,
按预设从两条腿 (COMEX 黄金/白银、WTI 原油) 取数后相除得到点位序列, 返回
平K线; 两条腿的日期对齐/精度与均值口径统一见 tracker.index_ratios。
美国信用利差 (IX.IG_OAS/BBB_OAS/HY_OAS/CCC_OAS, 目录条目带 fred 字段):
圣路易斯联储 FRED 免费图表数据端点 (ICE BofA 日频 OAS), 零鉴权; 只有利差点位,
无开高低 → 平K线, 单位百分点, 专属源无兜底。FRED 对 ICE BofA 系列当前只
提供约 3 年滚动窗口且忽略日期参数, 全量取回后本地裁剪。
美国国债收益率倒挂 (IX.US2Y/US10Y2Y/US10Y3M, 同样 fred 字段): FRED 的
DGS2 与 T10Y2Y/T10Y3M 日频序列, 提供完整历史; 利差为长端减短端, 负值即倒挂。
现成股债性价比/ERP (IX.CSI300_ERP/IX.SP500_ERP, erp 字段): 数据商直接给出
利差结果, 不在本地拼装。A股走乐咕乐股公开 API (日频 peSpread, 小数转百分点,
token=md5(日期)+页面 CSRF, 免登录); 美股走 eco3min 公开 CSV (月频, 已是百分点)。
只有点位无开高低 → 平K线, 可为负值, 专属源无兜底。
"""

from __future__ import annotations

import io
import json
import re
import time
import zipfile
from datetime import datetime
from hashlib import md5
from xml.etree import ElementTree as ET

import pandas as pd

from ..deps import akshare as _ak
from ..deps import requests as _requests
from ..symbols import INDEX_CATALOG, ParsedSymbol, index_key
from ..util import with_timeout
from .base import Provider, ordered_sources
from .stock_akshare import _AK_HIST_TIMEOUT
from .stock_yahoo import yahoo_history

__all__ = ["IndexProvider"]


def _catalog(p: ParsedSymbol) -> dict:
    """ParsedSymbol → 指数目录条目 (parse 已保证 key 合法)."""
    return INDEX_CATALOG[index_key(p.yahoo)]


def _flat_ohlc(df: pd.DataFrame) -> pd.DataFrame:
    """只有收盘价/点位的数据源 → 平K线 (open=high=low=close, volume=0)."""
    out = df.copy()
    out["open"] = out["high"] = out["low"] = out["close"]
    out["volume"] = 0.0
    return out[["date", "open", "high", "low", "close", "volume"]]


def _slice_range(
    df: pd.DataFrame, start_date: str, end_date: str | None
) -> pd.DataFrame:
    """akshare 返回全量历史, 本地按 start/end 过滤 (升序).

    end_date 为闭区间端点 (与调用方语义一致): 只取 <= end_date 的行,
    不能再 +1 天, 否则结束日会多返回一根 K 线。
    """
    out = df.copy()
    out["date"] = pd.to_datetime(out["date"]).dt.tz_localize(None)
    mask = out["date"] >= pd.Timestamp(start_date)
    if end_date:
        mask &= out["date"] <= pd.Timestamp(end_date)
    return out[mask].sort_values("date").reset_index(drop=True)


# ---------- FRED 信用利差源 (fred.stlouisfed.org) ----------

# fredgraph.xls 是 FRED 的公开图表数据端点: 零鉴权、无需 API key, 虽然后缀
# 是 .xls, 实际返回标准 XLSX (工作簿含 README + Daily 两个 sheet, Daily 里
# A 列 observation_date、B 列序列值)。fredgraph.csv 端点会被 FRED/Akamai
# 持续或间歇拦截返回 403 Access Denied, 而 .xls 端点稳定可用, 因此改走 .xls
# 并用标准库 zipfile+XML 解析 (不新增 openpyxl 依赖)。注意 .xls 端点同样
# 可能被前置 WAF 拦截, 所以国债收益率序列 (DGS2/T10Y2Y/T10Y3M) 优先从美国
# 财政部官方收益率曲线 CSV 自算并取差, FRED 只作兜底; 信用利差 OAS 仍需
# ICE BofA 数据, 只能走 FRED。
# ICE BofA 信用利差系列均为日频、单位百分点 (3.85 = 3.85%), 缺失观察值在
# XLSX 中为缺失单元格/空值, 统一丢弃以免把缺失日画成 0。
# 注意: FRED 目前对 ICE BofA 系列只提供约 3 年滚动窗口, 且 cosd/coed 日期参数
# 会被忽略 (实测传 1990 起仍只回 3 年), 因此全量取回后由 _slice_range 本地裁剪。
_FRED_GRAPH_URL = "https://fred.stlouisfed.org/graph/fredgraph.xls"
_FRED_TIMEOUT = 30.0
# 美国财政部官方日频 par yield curve CSV (国债常数到期收益率, 与 FRED
# DGS2/T10Y2Y/T10Y3M 同源; 无 Akamai 前置、无需 key, 一次返回完整历史)。
_TREASURY_CSV_URL = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
    "daily-treasury-rates.csv/all/all"
    "?type=daily_treasury_yield_curve&field_tdr_date_value=all&page&_format=csv"
)
_TREASURY_TIMEOUT = 30.0
# FRED series id → 财政部列: 单列取收益率; 双列取长端减短端算利差 (保留两位).
_TREASURY_SERIES_COLUMNS = {
    "DGS2": ("2 Yr",),
    "T10Y2Y": ("10 Yr", "2 Yr"),
    "T10Y3M": ("10 Yr", "3 Mo"),
}
# XLSX / 财政部 CSV 偶发 403/429/5xx 与网络超时时退避重试; 最后一轮仍失败再抛错.
_FRED_ATTEMPTS = 4
_TREASURY_ATTEMPTS = 2
_FRED_RETRY_DELAYS = (0.7, 1.4, 2.8)
_FRED_RETRY_STATUSES = frozenset({403, 429, 500, 502, 503, 504})
_FRED_XLSX_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_fred_sleep = time.sleep


def _get_with_retry(
    url: str,
    *,
    params: dict | None,
    timeout: float,
    label: str,
    attempts: int = _FRED_ATTEMPTS,
):
    """带退避重试的 GET; 返回最终响应 (由调用方 raise_for_status)."""
    req = _requests()
    r = None
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            r = req.get(url, params=params, timeout=timeout)
        except Exception as e:  # noqa: BLE001 - 网络/超时均可退避重试
            last_exc = e
            r = None
        else:
            status = int(getattr(r, "status_code", 0) or 0)
            if status not in _FRED_RETRY_STATUSES or attempt + 1 >= attempts:
                return r
        if attempt + 1 < attempts:
            _fred_sleep(
                _FRED_RETRY_DELAYS[min(attempt, len(_FRED_RETRY_DELAYS) - 1)]
            )
    if r is not None:
        return r
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"{label} 请求失败")


def _fred_get_graph(series: str):
    """带退避重试的 FRED 图表数据 GET; 返回最终响应 (由调用方 raise_for_status)."""
    return _get_with_retry(
        _FRED_GRAPH_URL,
        params={"id": series},
        timeout=_FRED_TIMEOUT,
        label=f"FRED 序列 {series}",
    )


def _treasury_history(
    series: str, start_date: str, end_date: str | None = None
) -> pd.DataFrame:
    """美国财政部 par yield curve CSV → 收益率或自算利差 (平K线).

    DGS2 直接取 "2 Yr"; T10Y2Y = "10 Yr" - "2 Yr"; T10Y3M = "10 Yr" - "3 Mo".
    财政部 CSV 与 FRED T10Y2Y/T10Y3M 同源, 自算利差四舍五入到两位小数与
    FRED 序列口径一致。full history 一次拉回后本地按 start/end 裁剪。
    """
    cols = _TREASURY_SERIES_COLUMNS.get(series)
    if not cols:
        raise ValueError(f"FRED 序列 {series} 无财政部自算映射")
    r = _get_with_retry(
        _TREASURY_CSV_URL,
        params=None,
        timeout=_TREASURY_TIMEOUT,
        label=f"Treasury 序列 {series}",
        attempts=_TREASURY_ATTEMPTS,
    )
    r.raise_for_status()
    try:
        raw = pd.read_csv(
            io.StringIO(r.text)
        )
    except (pd.errors.ParserError, pd.errors.EmptyDataError, AttributeError) as exc:
        raise RuntimeError(f"财政部收益率曲线 CSV 无法解析: {exc}") from exc
    if "Date" not in raw.columns or any(c not in raw.columns for c in cols):
        raise RuntimeError(
            f"财政部收益率曲线 CSV 缺少列: Date / {' / '.join(cols)}"
        )
    dates = pd.to_datetime(raw["Date"], format="%m/%d/%Y", errors="coerce")
    if len(cols) == 1:
        close = pd.to_numeric(raw[cols[0]], errors="coerce")
    else:
        close = (
            pd.to_numeric(raw[cols[0]], errors="coerce")
            - pd.to_numeric(raw[cols[1]], errors="coerce")
        ).round(2)
    df = pd.DataFrame({"date": dates, "close": close})
    df = df.dropna(subset=["date", "close"]).drop_duplicates("date", keep="last")
    if df.empty:
        raise RuntimeError(f"财政部序列 {series} 返回空序列")
    return _slice_range(_flat_ohlc(df), start_date, end_date)


def _fred_xlsx_bytes_to_df(content: bytes, series: str) -> pd.DataFrame:
    """FRED fredgraph.xls (XLSX) → date/close DataFrame (纯标准库解析)."""
    ns = _FRED_XLSX_NS
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            names = set(z.namelist())
            shared: list[str] = []
            if "xl/sharedStrings.xml" in names:
                root = ET.fromstring(z.read("xl/sharedStrings.xml"))
                shared = [
                    "".join(t.text or "" for t in si.iter(ns + "t"))
                    for si in root.findall(ns + "si")
                ]
            sheet_files = sorted(
                n
                for n in names
                if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)
            )
            rows: list[dict[str, str | None]] | None = None
            for sheet_file in sheet_files:
                root = ET.fromstring(z.read(sheet_file))
                parsed: list[dict[str, str | None]] = []
                for row_el in root.iter(ns + "row"):
                    cells: dict[str, str | None] = {}
                    for c in row_el.findall(ns + "c"):
                        m = re.match(r"[A-Z]+", c.get("r", ""))
                        col = m.group(0) if m else ""
                        t = c.get("t")
                        v_el = c.find(ns + "v")
                        if t == "s" and v_el is not None and v_el.text is not None:
                            try:
                                val: str | None = shared[int(v_el.text)]
                            except (ValueError, IndexError):
                                val = None
                        elif t == "inlineStr":
                            is_el = c.find(ns + "is")
                            val = (
                                "".join(
                                    tt.text or "" for tt in is_el.iter(ns + "t")
                                )
                                if is_el is not None
                                else None
                            )
                        else:
                            val = v_el.text if v_el is not None else None
                        cells[col] = val
                    if cells:
                        parsed.append(cells)
                if (
                    parsed
                    and str(parsed[0].get("A") or "")
                    .strip()
                    .lower()
                    .startswith("observation_date")
                ):
                    rows = parsed
                    break
    except (zipfile.BadZipFile, KeyError, ET.ParseError, ValueError) as exc:
        raise RuntimeError(
            f"FRED 序列 {series} 返回无法解析的 XLSX: {exc}"
        ) from exc
    if not rows:
        raise RuntimeError(f"FRED 序列 {series} 返回无法解析的 XLSX: 缺少数据表")
    data: list[tuple[object, object]] = []
    for row in rows[1:]:
        dv, cv = row.get("A"), row.get("B")
        if dv is None or cv is None or str(cv).strip() in ("", "."):
            continue
        try:
            date = pd.Timestamp("1899-12-30") + pd.to_timedelta(
                float(dv), unit="D"
            )
        except (TypeError, ValueError):
            date = pd.to_datetime(dv, errors="coerce")
        data.append((date, cv))
    if not data:
        raise RuntimeError(f"FRED 序列 {series} 返回空序列")
    df = pd.DataFrame(data, columns=["date", "close"])
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    df = df.dropna(subset=["date", "close"]).drop_duplicates("date", keep="last")
    if df.empty:
        raise RuntimeError(f"FRED 序列 {series} 返回空序列")
    return df


def _fred_graph_history(
    series: str, start_date: str, end_date: str | None = None
) -> pd.DataFrame:
    """FRED fredgraph.xls (XLSX) → 平K线 (缺失单元格丢弃)."""
    r = _fred_get_graph(series)
    r.raise_for_status()
    content = getattr(r, "content", None)
    if content is None:
        text = getattr(r, "text", "")
        content = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    df = _fred_xlsx_bytes_to_df(content, series)
    return _slice_range(_flat_ohlc(df), start_date, end_date)


def _fred_history(
    p: ParsedSymbol, start_date: str, end_date: str | None = None
) -> pd.DataFrame:
    """FRED 日频序列 → 平K线 (fred 字段 = FRED series id).

    信用利差是利差点位而非可交易价格, 所以 open=high=low=close、volume=0;
    周/月K由上层 resample_ohlc 聚合出区间高低。解析 fredgraph.xls 的 Daily
    sheet: A 列 observation_date (Excel 日期序号), B 列序列值; 缺失单元格与
    "." 占位统一丢弃, 避免把缺失日画成 0。

    国债收益率/倒挂利差 (DGS2/T10Y2Y/T10Y3M) 优先用美国财政部官方收益率
    曲线自算 (不经过 FRED/Akamai), 失败时才回退 FRED XLSX 端点; ICE BofA
    信用利差 OAS 无法由收益率拼出, 直接走 FRED XLSX。
    """
    series = _catalog(p)["fred"]
    if series in _TREASURY_SERIES_COLUMNS:
        try:
            return _treasury_history(series, start_date, end_date)
        except Exception as treasury_exc:  # noqa: BLE001 - 回退 FRED
            try:
                return _fred_graph_history(series, start_date, end_date)
            except Exception as fred_exc:  # noqa: BLE001 - 合并报错
                raise RuntimeError(
                    f"FRED 序列 {series} 取数失败 "
                    f"(财政部自算: {treasury_exc}; FRED: {fred_exc})"
                ) from fred_exc
    return _fred_graph_history(series, start_date, end_date)


# ---------- 中国水泥网源 (index.ccement.com) ----------

_CCEMENT_BASE = "https://index.ccement.com"
_CCEMENT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": "https://index.ccement.com/",
}
_CCEMENT_TIMEOUT = 15.0


def _ccement_post(path: str, data: dict) -> dict:
    """POST 水泥网 AJAX 端点, Code==200 校验后返回 Data 字段."""
    requests = _requests()
    r = requests.post(
        f"{_CCEMENT_BASE}/index/{path}",
        headers=_CCEMENT_HEADERS,
        data=data,
        timeout=_CCEMENT_TIMEOUT,
    )
    r.raise_for_status()
    j = r.json()
    if j.get("Code") != 200:
        raise RuntimeError(f"水泥网接口返回异常: {j.get('Msg')} ({path})")
    return j["Data"]


def _ccement_points(d: dict) -> pd.DataFrame:
    """dynamicIndexDate + dynamicIndex(All) 点位序列 → 日线 DataFrame (volume=0).

    独立端点用 dynamicIndex; getPriceIndex 聚合载荷用 dynamicIndexAll。
    """
    dates = d.get("dynamicIndexDate") or []
    vals = d.get("dynamicIndexAll") or d.get("dynamicIndex") or []
    if isinstance(vals, str):
        vals = json.loads(vals)
    if not dates or not vals:
        raise RuntimeError("水泥网接口返回空序列")
    df = pd.DataFrame(
        {"date": pd.to_datetime(dates), "close": [float(v) for v in vals]}
    )
    # 部分端点 (熟料/混凝土等) 同一日期会返回多条不同口径的记录 (如
    # ClinkerPrice 的 2016-11-15 有 4 个值)。下游 clean_ohlc 会 keep="last"
    # 去重, 但响应顺序不保证, 展示值会随机跳变。这里先按日期收敛到最后一
    # 条 (与下游口径一致), 再交给窗口过滤。
    df = df.drop_duplicates(subset="date", keep="last").sort_values("date")
    df["open"] = df["high"] = df["low"] = df["close"]
    df["volume"] = 0.0
    return df.reset_index(drop=True)


def _ccement_kline(d: dict | str) -> pd.DataFrame:
    """cementkline 周K 行 [ts, open, high, low, close, prev_close, chg, chg_pct] → DataFrame."""
    rows = json.loads(d) if isinstance(d, str) else d
    if not rows:
        raise RuntimeError("水泥网接口返回空K线")
    df = pd.DataFrame(
        rows,
        columns=["ts", "open", "high", "low", "close", "prev_close", "chg", "chg_pct"],
    )
    # ts 是毫秒时间戳。水泥网后端按中国交易日的本地零点生成, 但不同批数据
    # 有时落成 UTC 零点 —— 直接按 UTC 解释会把东八区零点那批显示成前一天
    # (例: 1767888000000 = 2026-01-09 00:00 +08, 按 UTC 是 2026-01-08 16:00,
    # 且会被 start_date 过滤误删)。统一转成 Asia/Shanghai 后剥时区取日期,
    # 对本来就是 UTC 零点的记录 (08:00 +08) 日期不变。
    df["date"] = (
        pd.to_datetime(df["ts"], unit="ms", utc=True)
        .dt.tz_convert("Asia/Shanghai")
        .dt.tz_localize(None)
        .dt.normalize()
    )
    df["volume"] = 0.0
    return df[["date", "open", "high", "low", "close", "volume"]]


def _ccement_history(
    p: ParsedSymbol, start_date: str, end_date: str | None = None
) -> pd.DataFrame:
    """目录条目 ccement 字段路由到对应端点; timeType=5 取全部历史, 本地过滤."""
    kind = _catalog(p)["ccement"]
    if kind == "kline":
        # CEMPI 主指数: 周K OHLC (日线无 OHLC, 蜡烛图用周K)。
        # timeType=5 会忽略 start/end 参数返回全部历史, 本地按窗口切片。
        d = _ccement_post(
            "priceindex/cementkline",
            {
                "start_time": start_date,
                "end_time": end_date or "",
                "areaV": "country",
                "timeType": "5",
            },
        )
        return _slice_range(_ccement_kline(d), start_date, end_date)
    if kind == "coal":
        # CCPDI 煤价差: getPriceIndex 中 coal_price 序列
        d = _ccement_post("priceindex/getPriceIndex", {"timeType": "5"})
        return _slice_range(_ccement_points(d["coal_price"]), start_date, end_date)
    if kind == "priceindex/po425zsline":
        d = _ccement_post(kind, {"areaV": "country", "timeType": "5"})
        return _slice_range(_ccement_points(d), start_date, end_date)
    # 熟料/混凝土/碎石/机制砂/砂浆: 各自端点, areaV=country + indexSign=1
    d = _ccement_post(kind, {"areaV": "country", "indexSign": "1", "timeType": "5"})
    return _slice_range(_ccement_points(d), start_date, end_date)


# ---------- 恒生指数公司官方 API (hsi.com.hk) ----------

# valueHistoryPub: 公开零鉴权 (无需 cookie/token/验证码, 只要 Referer 头),
# 固定返回滚动约 5 年日收盘; 不接受日期参数 (多传即 400 Bad Request),
# 故全量取回后本地按窗口切片。接口偏慢 (实测 5~12s), 由
# prices.get_index_history 的 SQLite 缓存兜住 (只付一次)。
# Referer 用任一指数详情页 URL 均可 (不校验 seriesCode 与 indexCodes 一致)。
_HSI_HISTORY_URL = (
    "https://www.hsi.com.hk/api/wsit-hsi-ddoc-ea-public-website-proxy"
    "/v1/product-data/pub/indexes/metadata/v2"
)
_HSI_REFERER = (
    "https://www.hsi.com.hk/en-hk/indexes/all-indexes/index-details/"
    "?seriesCode=ahpremium"
)
_HSI_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Referer": _HSI_REFERER,
}
_HSI_TIMEOUT = 30.0


def _hsi_history(
    p: ParsedSymbol, start_date: str, end_date: str | None = None
) -> pd.DataFrame:
    """恒生 valueHistoryPub 日收盘序列 → 平K线 (open=high=low=close).

    目录 hsi 字段 = 恒生内部指数代码 (恒生指数 → 00001.00, 恒生科技 → 02083.00)。
    恒生不发布指数的开/高/低 (实时接口 todayOpn 恒为 null), 故与水泥网
    点位数指数一样作平K线处理, 不虚构振幅。
    """
    r = _requests().get(
        _HSI_HISTORY_URL,
        params={
            "data": "valueHistoryPub",
            "language": "zh-cn",
            "indexCodes": _catalog(p)["hsi"],
        },
        headers=_HSI_HEADERS,
        timeout=_HSI_TIMEOUT,
    )
    r.raise_for_status()
    payload = r.json()
    if payload.get("code") != "0":
        raise RuntimeError(f"恒生接口返回异常: {payload.get('message') or payload}")
    records = (payload.get("data") or [{}])[0].get("valueHistory") or []
    if not records:
        raise RuntimeError("恒生接口返回空序列")
    df = pd.DataFrame(records)
    df["date"] = pd.to_datetime(df["date"])
    df["close"] = df["close"].astype(float)
    return _slice_range(_flat_ohlc(df), start_date, end_date)


# ---------- Cameco 官网铀价表 (monthly) ----------

# 页面服务端渲染完整月度历史表 (1988-01 起现货, 1996-03 起长协), 另外两张
# 透视表只覆盖近 5 年, 故固定取第一张。Cameco 说明其价格是 UxC + TradeTech
# 月末价的行业平均; 无开高低, 与恒生/水泥网点位指数一样作平K线。
_CAMECO_URL = "https://www.cameco.com/invest/markets/uranium-price"
_CAMECO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    # 固定英文页, 避免按地域返回翻译后的表头导致列名匹配失败
    "Accept-Language": "en-US,en;q=0.9",
}
_CAMECO_TIMEOUT = 30.0


def _cameco_history(
    p: ParsedSymbol, start_date: str, end_date: str | None = None
) -> pd.DataFrame:
    """Cameco 铀价表 → 月度平K线 (cameco 字段: spot=现货 / lt=长协).

    日期统一到月末: 源站早期记为月初、近年记为月末, 若保留原值会给人
    「同一个月两个点」的错觉, 也会让按截止日的切片出现未来数据。
    """
    field = _catalog(p)["cameco"]
    r = _requests().get(_CAMECO_URL, headers=_CAMECO_HEADERS, timeout=_CAMECO_TIMEOUT)
    r.raise_for_status()
    try:
        tables = pd.read_html(io.StringIO(r.text))
    except ValueError as exc:
        raise RuntimeError(f"Cameco 页面未找到铀价表格: {exc}") from exc
    if not tables:
        raise RuntimeError("Cameco 页面未找到铀价表格")
    raw = tables[0].rename(
        columns={
            tables[0].columns[0]: "date",
            "Uranium Spot Price": "spot",
            "Long-term Uranium Price": "lt",
        }
    )
    if field not in raw.columns:
        raise RuntimeError(f"Cameco 铀价表缺少 {field} 列")
    df = raw[["date", field]].rename(columns={field: "close"}).copy()
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    df = df.dropna(subset=["date", "close"])
    if df.empty:
        raise RuntimeError("Cameco 铀价表返回空序列")
    # 月末锚点: 同一月份只保留一个点, 且截止日早于月末时不会提前泄露当月价格
    df["date"] = df["date"].dt.to_period("M").dt.to_timestamp("M")
    # 源站存在整月重复行 (实测 2019-06 出现两条完全相同的记录): 显式去重,
    # 否则 provider 返回值里会有两根同日期 K 线 (下游 clean_ohlc 虽会兜住,
    # 但 provider 自身的契约就是「每月一个点」)
    df = df.drop_duplicates(subset="date", keep="last")
    return _slice_range(_flat_ohlc(df), start_date, end_date)


# ---------- yfinance 源 ----------


def _yf_history(
    p: ParsedSymbol, start_date: str, end_date: str | None = None
) -> pd.DataFrame:
    return yahoo_history(
        _catalog(p)["yf"], start_date, end_date, ensure_volume=True
    )


# ---------- akshare 源 (新浪商品期货主力连续) ----------


def _ak_futures_history(
    p: ParsedSymbol, start_date: str, end_date: str | None = None
) -> pd.DataFrame:
    """新浪期货主力连续 (目录 futures 字段, 如 LC0=碳酸锂): 全量历史, 本地切片.

    主力连续按新浪规则拼接 (近月合约序列), 换月处有跳空, 属正常构造;
    单合约历史不在目录口径内 (futures_zh_daily_sina 需指定具体合约月).
    """
    symbol = _catalog(p)["futures"]
    # 底层 requests.get 无 timeout: TCP 半开时可挂到分钟级, 而 index-kline
    # 跑在主线程 → 整条命令卡死无提示
    raw = with_timeout(lambda: _ak().futures_main_sina(symbol=symbol), _AK_HIST_TIMEOUT)
    if raw is None or raw.empty:
        raise RuntimeError(f"主力连续 {symbol}: akshare 返回空数据")
    df = raw.rename(
        columns={
            "日期": "date",
            "开盘价": "open",
            "最高价": "high",
            "最低价": "low",
            "收盘价": "close",
            "成交量": "volume",
        }
    )
    keep = [
        c for c in ("date", "open", "high", "low", "close", "volume") if c in df.columns
    ]
    return _slice_range(df[keep], start_date, end_date)


# ---------- akshare 源 (新浪指数) ----------


def _ak_index_history(
    p: ParsedSymbol, start_date: str, end_date: str | None = None
) -> pd.DataFrame:
    entry = _catalog(p)
    ak_code = entry.get("ak") or _AK_US_SINA.get(index_key(p.yahoo))
    if not ak_code:
        raise ValueError(f"{p.yahoo}: akshare 源未收录该指数")
    if ak_code.startswith(("sh", "sz")):
        raw = with_timeout(
            lambda: _ak().stock_zh_index_daily(symbol=ak_code), _AK_HIST_TIMEOUT
        )
    else:
        raw = with_timeout(
            lambda: _ak().index_us_stock_sina(symbol=ak_code), _AK_HIST_TIMEOUT
        )
    df = raw.rename(columns={raw.columns[0]: "date"})
    keep = [
        c for c in ("date", "open", "high", "low", "close", "volume") if c in df.columns
    ]
    if "volume" not in keep:
        df["volume"] = 0.0
        keep.append("volume")
    return _slice_range(df[keep], start_date, end_date)


# 美股主要指数的新浪代码 (index_us_stock_sina); 标普 500 新浪用 .INX
# 注意: index_us_stock_sina 仅支持 {.IXIC, .DJI, .INX, .NDX}, 故不收 RUT
# (Yahoo 无对应新浪码, 收了也只会在兜底时失败)
_AK_US_SINA = {
    "SPX": ".INX",
    # 纳斯达克 100 必须用 .NDX; .IXIC 是纳斯达克综合指数 (口径不同, 成分股
    # 数量与点位都不同), 用错会在 yfinance 失败时静默展示另一条指数。
    "NDX": ".NDX",
    "DJI": ".DJI",
}


# ---------- 派生比率指数 (金银比 / 金油比) ----------


def _ratio_history(
    p: ParsedSymbol, start_date: str, end_date: str | None = None
) -> pd.DataFrame:
    """派生比率指数 → 平K线 (open=high=low=close, volume=0).

    比率没有原生开高低: 两条腿分别走各自的指数源链取到日线, 相除后得到
    点位序列; 周/月K由上层 resample_ohlc 聚合出区间高低。比率结果是派生
    数据, 但对外与普通指数一致 (IX.<KEY>), 由 prices.get_index_history
    按 index: 前缀缓存, 不额外引入独立行情源。
    """
    from .. import index_ratios
    from ..symbols import parse as _parse

    preset_key = _catalog(p).get("ratio")
    preset = index_ratios.PRESET_BY_KEY.get(preset_key or "")
    if preset is None:
        raise ValueError(f"{p.yahoo}: 未配置比率预设")
    provider = IndexProvider()
    frames: dict[str, pd.DataFrame] = {}
    for leg in preset.symbols:
        frames[leg] = provider.fetch_history(_parse(leg), start_date, end_date)
    curve = index_ratios.build_ratio_curve(frames, preset.key, period="daily")
    rows = curve.get("data") or []
    if not rows:
        raise RuntimeError(f"{p.yahoo}: 比率序列无有效数据")
    df = pd.DataFrame(
        {
            "date": pd.to_datetime([r["time"] for r in rows]),
            "close": [float(r["value"]) for r in rows],
        }
    )
    df["open"] = df["high"] = df["low"] = df["close"]
    df["volume"] = 0.0
    return _slice_range(
        df[["date", "open", "high", "low", "close", "volume"]],
        start_date,
        end_date,
    )


# ---------- 现成 ERP / 股债利差源 (不再本地拼两条腿) ----------

# 乐咕乐股股债利差 (沪深300): 页面给出 CSRF, API 的 token 是当天日期的 md5,
# 两者都是公开值、无需登录。字段 peSpread 为小数 (0.0631 = 6.31 个百分点)。
_LG_ERP_PAGE = "https://legulegu.com/stockdata/equity-bond-spread"
_LG_ERP_URL = "https://legulegu.com/api/stockdata/equity-bond-spread"
_LG_ERP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
    "Referer": _LG_ERP_PAGE,
}
# eco3min 的 S&P500 ERP CSV: 公开直链, 无 API key, 列为 date/equity_risk_premium
# (百分点, 可为负); 底层基于 Shiller ie_data.xls, 约每月更新一次。
_ERP_CSV_URL = "https://eco3min.fr/dataset/equity-risk-premium.csv"
_ERP_TIMEOUT = 20.0


def _lg_erp_rows() -> list[dict]:
    """乐咕乐股股债利差原始记录; 单独拆出便于测试 monkeypatch 与错误提示."""
    session = _requests().Session()
    page = session.get(_LG_ERP_PAGE, headers=_LG_ERP_HEADERS, timeout=_ERP_TIMEOUT)
    page.raise_for_status()
    match = re.search(r'<meta\s+name="_csrf"\s+content="([^"]+)"', page.text)
    if match is None:
        raise RuntimeError("乐咕乐股页面缺少 _csrf 令牌 (可能已改版或被拦截)")
    token = md5(datetime.now().date().isoformat().encode("utf-8")).hexdigest()
    r = session.get(
        _LG_ERP_URL,
        params={"token": token, "code": "000300.SH"},
        cookies=page.cookies,
        headers={**_LG_ERP_HEADERS, "X-CSRF-Token": match.group(1)},
        timeout=_ERP_TIMEOUT,
    )
    r.raise_for_status()
    rows = (r.json() or {}).get("data")
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("乐咕乐股股债利差返回空序列")
    return rows


def _lg_erp_history(
    p: ParsedSymbol, start_date: str, end_date: str | None = None
) -> pd.DataFrame:
    """乐咕乐股日频股债利差 → 平K线; peSpread 小数换算成百分点."""
    from .. import index_erp

    preset = index_erp.preset_for_index(p.yahoo)
    if preset is None or preset.source != "legulegu":
        raise ValueError(f"{p.yahoo}: 不是乐咕乐股 ERP 指数")
    df = pd.DataFrame(_lg_erp_rows())
    if df.empty or not {"date", "peSpread"} <= set(df.columns):
        raise RuntimeError(f"{p.yahoo}: 乐咕乐股股债利差缺少必要字段")
    out = pd.DataFrame(
        {
            "date": pd.to_datetime(df["date"], errors="coerce"),
            "close": pd.to_numeric(df["peSpread"], errors="coerce") * 100.0,
        }
    )
    out = out.dropna(subset=["date", "close"]).drop_duplicates("date", keep="last")
    if out.empty:
        raise RuntimeError(f"{p.yahoo}: 乐咕乐股股债利差全部为缺失值")
    return _slice_range(_flat_ohlc(out.sort_values("date")), start_date, end_date)


def _erp_csv_history(
    p: ParsedSymbol, start_date: str, end_date: str | None = None
) -> pd.DataFrame:
    """eco3min 月频 ERP CSV → 平K线 (已是百分点, 负值原样保留)."""
    from .. import index_erp

    preset = index_erp.preset_for_index(p.yahoo)
    if preset is None or preset.source != "eco3min":
        raise ValueError(f"{p.yahoo}: 不是 eco3min ERP 指数")
    r = _requests().get(_ERP_CSV_URL, timeout=_ERP_TIMEOUT)
    r.raise_for_status()
    try:
        raw = pd.read_csv(io.StringIO(r.text))
    except (pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        raise RuntimeError(f"ERP CSV 无法解析: {exc}") from exc
    if "equity_risk_premium" not in raw.columns or "date" not in raw.columns:
        raise RuntimeError("ERP CSV 缺少 date/equity_risk_premium 列")
    out = pd.DataFrame(
        {
            "date": pd.to_datetime(raw["date"], errors="coerce"),
            "close": pd.to_numeric(raw["equity_risk_premium"], errors="coerce"),
        }
    )
    out = out.dropna(subset=["date", "close"]).drop_duplicates("date", keep="last")
    if out.empty:
        raise RuntimeError(f"{p.yahoo}: ERP CSV 返回空序列")
    return _slice_range(_flat_ohlc(out.sort_values("date")), start_date, end_date)


def _erp_history(
    p: ParsedSymbol, start_date: str, end_date: str | None = None
) -> pd.DataFrame:
    """按预设 source 路由到现成 ERP 源 (无第二数据源)."""
    from .. import index_erp

    preset = index_erp.preset_for_index(p.yahoo)
    if preset is None:
        raise ValueError(f"{p.yahoo}: 未配置 ERP 预设")
    if preset.source == "legulegu":
        return _lg_erp_history(p, start_date, end_date)
    if preset.source == "eco3min":
        return _erp_csv_history(p, start_date, end_date)
    raise ValueError(f"{p.yahoo}: 未知 ERP 数据源 {preset.source}")


class IndexProvider(Provider):
    """宏观/风险指数域: 中国指数 akshare 优先, 其余 yfinance 主源 + 新浪兜底.

    商品期货 (futures 字段) 与水泥网 (ccement 字段) 为各自专属源, 无兜底;
    恒生官方 API (hsi 字段) 同理, 官网零鉴权但仅约 5 年滚动窗口;
    Cameco 铀价 (cameco 字段) 为月频专属源, 无第二数据源;
    FRED 信用利差/国债利差 (fred 字段) 为日频专属源, 无第二数据源;
    现成 ERP (erp 字段) 按预设走乐咕乐股/eco3min 专属源, 无第二数据源。
    """

    name = "index"

    def quote_sources(self, p: ParsedSymbol, prefer_first: bool = False) -> list:
        raise NotImplementedError("指数域仅提供历史K线, 无实时行情")

    def history_sources(
        self,
        p: ParsedSymbol,
        start_date: str,
        end_date: str | None,
        prefer_first: bool = False,
    ) -> list:
        def ak():
            return _ak_index_history(p, start_date, end_date)

        def yf():
            return _yf_history(p, start_date, end_date)

        def cc():
            return _ccement_history(p, start_date, end_date)

        def hs():
            return _hsi_history(p, start_date, end_date)

        def ft():
            return _ak_futures_history(p, start_date, end_date)

        def cm():
            return _cameco_history(p, start_date, end_date)

        def rt():
            return _ratio_history(p, start_date, end_date)

        def fr():
            return _fred_history(p, start_date, end_date)

        def er():
            return _erp_history(p, start_date, end_date)

        # 健康观测按 source id 归并; 这些是局部 lambda 样式的包装函数,
        # 函数名 (ak/yf/cc/hs/ft/cm/rt/fr/er) 无法反推来源, 显式打标。
        for _fn, _sid in (
            (ak, "akshare_em"),
            (yf, "yfinance"),
            (cc, "ccement"),
            (hs, "hsi"),
            (ft, "akshare_em"),
            (cm, "cameco"),
            (rt, "ratio"),
            (fr, "fred"),
            (er, "erp"),
        ):
            _fn.__source_id__ = _sid

        # 派生比率指数: 目录带 ratio 字段, 由两条腿计算 (无独立行情源)
        if _catalog(p).get("ratio"):
            return [rt]
        # 现成 ERP: 目录带 erp 字段, 数据商直接给结果 (无第二数据源)
        if _catalog(p).get("erp"):
            return [er]
        # FRED 信用利差: 目录带 fred 字段, 专属源 (无第二数据源)
        if _catalog(p).get("fred"):
            return [fr]
        # Cameco 铀价: 目录带 cameco 字段, 月频专属源 (无第二数据源)
        if _catalog(p).get("cameco"):
            return [cm]
        # 水泥网指数: 目录带 ccement 字段, 专属源 (无第二数据源)
        if _catalog(p).get("ccement"):
            return [cc]
        # 恒生指数公司官方 API: 目录带 hsi 字段, 专属源 (无第二数据源)
        if _catalog(p).get("hsi"):
            return [hs]
        # 商品期货: 目录带 futures 字段 (新浪主力连续), 专属源 (无第二数据源)
        if _catalog(p).get("futures"):
            return [ft]
        ak_supported = bool(_catalog(p).get("ak")) or index_key(p.yahoo) in _AK_US_SINA
        if not ak_supported:
            # 只有 yfinance 可用: 显式顺序里即使写了 akshare 也无法执行
            return [yf]
        from .. import source_order as so

        order = so.display_order(
            "index",
            "history",
            akshare_supported=True,
            akshare_first=bool(_catalog(p).get("ak")) or prefer_first,
        )
        return ordered_sources(order, {"akshare_em": ak, "yfinance": yf})
