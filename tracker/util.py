"""共享小工具."""

from __future__ import annotations

import math
import os
import tempfile
import threading
import time
from concurrent.futures import Future, InvalidStateError
from datetime import date, datetime
from pathlib import Path

#: with_timeout 同时存活的守护线程上限. 阻塞型第三方调用超时后线程无法被
#: 强杀, 只能等它自己返回; 若上游永久挂起 (TCP 半开/DNS 卡死), 无上限的
#: 「每调用一线程」会把线程与 socket 一起耗光. 达到上限时直接快速失败,
#: 让调用方按数据源降级, 而不是继续制造不可回收的线程.
#: 正常并发 (日历 24 + 基本面 8 + K线 4 + 其它) 远低于 64, 可通过环境变量调整。
TIMEOUT_THREADS_MAX = 64
try:
    TIMEOUT_THREADS_MAX = max(
        1, int(os.environ.get("TRACKER_TIMEOUT_THREADS", "64") or 64)
    )
except ValueError:
    pass
_timeout_threads = 0
_timeout_threads_lock = threading.Lock()


def prune_ttl_cache(
    cache: dict,
    ttl: float,
    *,
    now: float | None = None,
    maxsize: int | None = None,
    ts_index: int = 0,
) -> None:
    """就地清理 TTL 字典缓存中的过期项, 并按时间戳淘汰超额的最旧项.

    各数据源模块的进程内缓存都是 ``key -> (timestamp, payload)`` 形态, 原先
    只在命中时判断 TTL, 过期键永不删除: 常驻页面/保温进程查询过的所有代码、
    日期区间会一直占着内存。这里在写入新条目时顺带清理, 不改变命中语义。

    ts_index: 时间戳在 value 元组中的下标 (个别缓存是 ``(payload, ts)``)。
    """
    current = time.time() if now is None else now
    expired = [k for k, v in cache.items() if current - v[ts_index] >= ttl]
    for k in expired:
        cache.pop(k, None)
    if maxsize is not None and len(cache) > maxsize:
        oldest = sorted(cache, key=lambda k: cache[k][ts_index])[
            : len(cache) - maxsize
        ]
        for k in oldest:
            cache.pop(k, None)


def finite_float(value: object) -> float | None:
    """可选数值归一: None/空串/不可解析/NaN/±Inf → None, 其余转 float.

    配置、缓存、数据源响应和持仓文件都会出现 ``"nan"``/``inf``/``None`` 等
    非有限字面量。各模块曾各写一份同样的归一函数, 口径容易漂移 (例如只挡
    NaN 不挡 Inf), 统一收敛到这里。
    """
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def positive_float(value: object) -> float | None:
    """可选数值归一: 仅保留 >0 的有限值 (价格/市值/汇率口径)."""
    f = finite_float(value)
    return f if f is not None and f > 0 else None


def non_negative_float(value: object) -> float | None:
    """可选数值归一: 仅保留 >=0 的有限值 (比率/成本口径)."""
    f = finite_float(value)
    return f if f is not None and f >= 0 else None


def first_column(df, *names: str):
    """按候选列名找列 (数据源列名偶有空格/别名漂移), 找不到返回 None."""
    by_name = {str(c).strip(): c for c in df.columns}
    for name in names:
        if name in by_name:
            return by_name[name]
    return None


def _read_umask() -> int:
    """在模块导入时读取一次进程 umask.

    os.umask 没有只读接口, 只能「先设再还原」; 这一步不是原子的, 两个线程
    同时读取会互相覆盖。文件权限依赖它, 故只在导入阶段取一次。
    """
    cur = os.umask(0o022)
    os.umask(cur)
    return cur


_UMASK = _read_umask()


def current_umask() -> int:
    """当前进程 umask (导入时缓存, 运行时不再改动全局状态)."""
    return _UMASK


def atomic_write_bytes(
    path: str | Path,
    payload: bytes | str,
    *,
    encoding: str = "utf-8",
    newline: str | None = None,
    fsync_dir: bool = False,
) -> None:
    """原子写文件: 同目录临时文件 → fsync → 保留权限 → os.replace.

    写入中途中断不会留下半截文件; 目标目录不存在时自动创建。临时文件是
    mkstemp 的 0600, 直接 replace 会让其它用户/容器内其它 UID 读不到,
    因此落盘前按普通 open() 语义恢复权限 (已存在保留原 mode, 新建 0666 & ~umask)。

    fsync_dir: 额外 fsync 父目录, 保证 rename 的目录项落盘 (掉电后不丢最后一次
    保存)。用于持仓/自选等用户数据; 导出文件等可再生的输出可不开启。
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp")
    try:
        if isinstance(payload, bytes):
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
        else:
            # newline 交给调用方: ICS/CSV 文本自身已含 CRLF, 默认翻译会变 \r\r\n
            with os.fdopen(fd, "w", encoding=encoding, newline=newline) as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
        try:
            os.chmod(
                tmp,
                p.stat().st_mode & 0o7777
                if p.exists()
                else 0o666 & ~current_umask(),
            )
        except OSError:
            pass
        os.replace(tmp, p)
        if fsync_dir:
            try:
                dfd = os.open(str(p.parent), getattr(os, "O_DIRECTORY", os.O_RDONLY))
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            except OSError:
                pass
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _strip_tz(value):
    """单个日期值剥时区 (字符串先解析; 无法解析原样返回交给 to_datetime)."""
    import pandas as pd

    if isinstance(value, str):
        try:
            parsed = pd.Timestamp(value)
        except Exception:  # noqa: BLE001 - 非法日期交给 to_datetime coerce 成 NaT
            return value
        if parsed.tzinfo is not None:
            return parsed.tz_localize(None)
        return parsed
    if isinstance(value, pd.Timestamp) and value.tzinfo is not None:
        return value.tz_localize(None)
    return value


def normalize_dates(values):
    """日期列 → naive datetime; 兼容字符串/aware/naive 混合输入.

    直接对混合 aware/naive 的列调用 ``pd.to_datetime`` 会把 aware 项静默
    转成 NaT, 丢失整段日期; 逐元素剥时区后再解析更稳。
    """
    import pandas as pd

    if isinstance(values, (pd.Series, pd.Index)):
        clean = values.map(_strip_tz)
    else:
        clean = pd.Series(values).map(_strip_tz)
    return pd.to_datetime(clean, errors="coerce")


def summarize_series(df, value_col: str = "value") -> dict:
    """日期序列摘要 (最新/区间变化/高低点/均值/中位数/分位).

    供估值历史摘要与 A/H 溢价摘要共用; pandas 惰性导入保持 CLI 冷启动轻量。
    """
    import pandas as pd

    if df is None or df.empty or value_col not in df.columns:
        return {}
    d = df.dropna(subset=[value_col]).sort_values("date")
    if d.empty:
        return {}
    vals = d[value_col].astype(float)
    last = d.iloc[-1]
    first = d.iloc[0]
    high_idx = vals.idxmax()
    low_idx = vals.idxmin()

    def _date(i) -> str:
        return pd.Timestamp(d.loc[i, "date"]).strftime("%Y-%m-%d")

    latest = float(last[value_col])
    first_val = float(first[value_col])
    return {
        "bars": int(len(d)),
        "first_date": pd.Timestamp(first["date"]).strftime("%Y-%m-%d"),
        "last_date": pd.Timestamp(last["date"]).strftime("%Y-%m-%d"),
        "latest": latest,
        "first": first_val,
        "change": latest - first_val,
        "mean": float(vals.mean()),
        "median": float(vals.median()),
        "high": float(vals.max()),
        "high_date": _date(high_idx),
        "low": float(vals.min()),
        "low_date": _date(low_idx),
        "percentile": float((vals <= latest).mean() * 100.0),
    }


def parse_date_loose(value: object) -> date | None:
    """date/datetime/pandas Timestamp/NaT/'YYYY-MM-DD'/'YYYY/MM/DD' → date.

    脏输入 (None/NaT/空串/非法日期/布尔) 返回 None, 不抛异常。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        if value != value:  # pandas NaT
            return None
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    if not s or s.lower() in ("nat", "nan", "none"):
        return None
    s = s[:10]
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def canonical_or_upper(raw: object) -> str:
    """代码 → Yahoo 规范形式; 无法识别时退回去空白大写 (调用方随后报错)."""
    from .symbols import canonical

    text = str(raw or "").strip()
    return canonical(text) or text.upper()


def format_price(value: object) -> str:
    """价格精度随量级: >=100 两位, >=1 三位, 其余四位; 缺失显示破折号."""
    v = finite_float(value)
    if v is None:
        return "—"
    if v >= 100:
        return f"{v:,.2f}"
    if v >= 1:
        return f"{v:,.3f}"
    return f"{v:.4f}"


def format_ratio(value: object) -> str:
    """PE/PB 等倍数: 缺失显示破折号 (不把 None 显示成 0)."""
    v = finite_float(value)
    return "—" if v is None else f"{v:.2f}"


def format_pct(value: object) -> str:
    """百分数 (输入已是 0-100 口径): 缺失显示破折号."""
    v = finite_float(value)
    return "—" if v is None else f"{v:.2f}%"


def format_ts(value: float) -> str:
    """Unix 时间戳 → "YYYY-MM-DD HH:MM"; 缺失/0 显示破折号.

    CLI 表格与基本面页展示缓存抓取时间时共用同一口径, 避免两处
    strftime 格式各改各的。
    """
    if not value:
        return "—"
    return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M")


def dict_field_str(value: object, key: str) -> str:
    """dict 取字段转字符串; 非 dict / 空值 → 空串.

    区块链 API 的 hash / pubkey 字段有时直接是字符串, 有时是
    ``{"hash": "0x..."}``, 钱包历史的两处解析统一走这里。
    """
    if isinstance(value, dict):
        return str(value.get(key) or "")
    return str(value or "")


def lookup_key(mapping: dict, value: object, *, upper: bool = False):
    """按字符串键查表: 去空白, 可选大写归一; 未知键返回 None.

    指数叠加预设的下拉标签与指数代码各自有 6 份 ``MAP.get(str(x).strip())``
    包装, 收敛到这里避免 strip/upper 口径漂移。
    """
    key = str(value or "").strip()
    if upper:
        key = key.upper()
    return mapping.get(key)


def as_bool(value: object, default: bool = False) -> bool:
    """宽松布尔归一: 手改 JSON 的 "false"/0/"" 不能被 bool() 当 True.

    storage / webdav / eodhd 读取配置时共用同一口径, 避免各写一份后
    "0"/"off"/空串的处理逐渐漂移。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off", ""):
            return False
    return default


def records(df) -> list[dict]:
    """DataFrame → records (NaN/NaT 转 None 便于 JSON 序列化).

    放在 util 而不是 cli/_common: services 层也要用它, 从 cli 导入会触发
    `tracker.cli.__init__` → cli/export → services.snapshot 的循环导入。
    """
    import pandas as pd

    if df is None or df.empty:
        return []
    return df.astype(object).where(pd.notnull(df), None).to_dict(orient="records")


def with_timeout(fn, timeout: float, *args, **kwargs):
    """在守护线程中执行 fn 并强制超时, 避免阻塞型调用卡死.

    使用 daemon 线程而非 ThreadPoolExecutor, 因为后者的 __exit__ 会
    shutdown(wait=True), 即使 future.result 超时也会阻塞等待卡死的
    线程结束, 使超时形同虚设。守护线程在主进程退出时会被强制回收。

    代价是超时后线程只能等它自己返回; 上游永久挂起时会持续占用线程与
    socket。因此设置 ``TIMEOUT_THREADS_MAX`` 上限: 达到上限后不再新建
    线程, 直接抛 TimeoutError, 让调用方降级到下一数据源。
    """
    global _timeout_threads
    with _timeout_threads_lock:
        if _timeout_threads >= TIMEOUT_THREADS_MAX:
            raise TimeoutError(
                f"并发阻塞调用已达上限 ({TIMEOUT_THREADS_MAX}), 稍后重试"
            )
        _timeout_threads += 1

    fut: Future = Future()

    def _runner():
        global _timeout_threads
        try:
            try:
                result = fn(*args, **kwargs)
            except BaseException as e:  # noqa: BLE001 - 透传给调用方
                try:
                    fut.set_exception(e)
                except InvalidStateError:  # 调用方已超时取消
                    pass
            else:
                try:
                    fut.set_result(result)
                except InvalidStateError:  # 调用方已超时取消
                    pass
        finally:
            with _timeout_threads_lock:
                _timeout_threads -= 1

    try:
        t = threading.Thread(target=_runner, daemon=True)
        t.start()
    except BaseException:
        with _timeout_threads_lock:
            _timeout_threads -= 1
        raise
    try:
        return fut.result(timeout=timeout)
    except Exception:
        fut.cancel()
        raise
