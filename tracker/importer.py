"""统一持仓导入管道: IBKR 账户 / 链上钱包 / A股券商文件 → portfolio.json.

各来源的采集函数 collect_*() 统一返回 (rows, skipped):
rows 为 [{symbol, quantity, avg_cost?, type?}] (symbol 已是 Yahoo 规范代码),
skipped 为无法导入/查询失败的说明 (不阻断整体导入).

merge_holdings() 与 apply_import() 是合并与写盘的唯一入口, 支持两种模式:
  - append    追加合并: 已有代码更新 quantity (row 带 avg_cost 时一并更新),
              新代码追加, 其余持仓原样保留。带 import_source 溯源键的行
              (钱包导入) 按 (代码, 来源) 合并: 同来源覆盖 (重复导入幂等),
              不同来源累加 (多链/多地址同名代币不互相覆盖)
  - overwrite 覆盖:     忽略现有持仓, 全部由本次 rows 组成

apply_import() 保留文件中的 base_currency 与其它自定义键 (如 _说明)。

CLI (tracker import <来源>) 与 Streamlit「导入」页共用本模块;
tracker.ibkr_sync / tracker.ashare_sync 的 run_sync 为兼容入口.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .storage import edit_portfolio, load_portfolio, parse_lists
from .util import canonical_or_upper as _norm_sym

MODE_APPEND = "append"
MODE_OVERWRITE = "overwrite"
IMPORT_MODES = (MODE_APPEND, MODE_OVERWRITE)


def normalize_row(row: dict) -> dict:
    """导入行归一化: symbol 转 Yahoo 规范代码, quantity 转 float."""
    r = dict(row)
    r["symbol"] = _norm_sym(r.get("symbol", ""))
    if "quantity" in r:
        r["quantity"] = float(r["quantity"])
    return r


def _merge_key(row: dict) -> tuple[str, str]:
    """合并键: (代码, 导入来源).

    无 import_source 的普通导入 (IBKR / A股券商文件) 沿用「按代码覆盖」语义,
    保证同一账户重复同步是幂等的。
    """
    return (_norm_sym(row.get("symbol", "")), str(row.get("import_source") or ""))


def _aggregate_rows(rows: list[dict]) -> list[dict]:
    """同一批导入里同 (代码, 来源) 的多行先合并为一行 (数量相加).

    券商导出/长桥渠道常把同一代码拆成多行 (普通+信用账户、多股东账户、
    多交易渠道)。逐行进入下面的覆盖逻辑时, 后一行会替换前一行的数量,
    静默丢掉先出现的持仓; 先聚合才能得到真实总量。
    """
    out: dict[tuple[str, str], dict] = {}
    for r in rows:
        key = _merge_key(r)
        cur = out.get(key)
        if cur is None:
            out[key] = dict(r)
            continue
        prev_qty = float(cur.get("quantity") or 0)
        add_qty = float(r.get("quantity") or 0)
        cur["quantity"] = prev_qty + add_qty
        # 多账户成本不同: 能拿到全部成本时按数量加权 (100@10 + 200@20 =
        # 300@16.67); 任一腿缺失成本则标记为未知, 不能拿先出现那条腿的
        # 成本套到合并后的全部数量上 (那会把 300@16.67 算成 300@10)。
        cur_cost = cur.get("avg_cost")
        add_cost = r.get("avg_cost")
        if cur_cost is None or add_cost is None:
            cur["avg_cost"] = None
        elif (prev_qty < 0) != (add_qty < 0):
            # 多空腿混合时不能用签名数量做加权: 10@100 + (-5)@200 会算出
            # 净 5 股、成本 0, 后续把全部市值当盈利。方向不一致时成本未知
            # 比一个确定错误的值更安全。
            cur["avg_cost"] = None
        else:
            total_qty = cur["quantity"]
            cur["avg_cost"] = (
                (prev_qty * float(cur_cost) + add_qty * float(add_cost))
                / total_qty
                if total_qty
                else None
            )
        for k, v in r.items():
            cur.setdefault(k, v)
    return list(out.values())


# ---------------------------------------------------------------------------
# 采集 (各来源 → 统一 rows)
# ---------------------------------------------------------------------------


def collect_ibkr(mode: str | None = None) -> tuple[list[dict], list[str]]:
    """从 IB Gateway 账户读取股票持仓. mode: paper/live/None(按 ibkr.json 配置)."""
    from . import ibkr

    cfg = ibkr.load_config()
    if mode:
        cfg["mode"] = mode
    positions = ibkr.fetch_positions(cfg)
    return ibkr.positions_to_rows(positions)


def collect_longport() -> tuple[list[dict], list[str]]:
    """从长桥账户读取股票持仓 (需先完成 OAuth 登录 / 配置 API Key)."""
    from . import longport

    positions = longport.fetch_stock_positions()
    return longport.positions_to_rows(positions)


def collect_ashare_file(path: str | Path) -> tuple[list[dict], list[str]]:
    """解析 A股券商客户端导出的持仓文件 (CSV/Excel)."""
    from .ashare_sync import parse_positions_file

    return parse_positions_file(path)


def wallet_source(result: dict) -> str:
    """钱包查询结果 → 来源记账键 (链 + 地址); CLI/UI 重导时据此清理旧余额."""
    return f"wallet:{result.get('chain') or ''}:{result.get('address') or ''}"


def wallet_rows(result: dict) -> list[dict]:
    """wallet.import_wallet() 结果 → portfolio rows (无 avg_cost, 导入后补填).

    带 import_source 溯源键 (链 + 地址): 同一地址重复导入按代码覆盖 (幂等),
    不同地址/链的同名代币 (如 eth 与 bsc 上的 USDT-USD) 在合并时累加,
    避免多钱包余额互相覆盖造成静默丢失。
    """
    source = wallet_source(result)
    rows: list[dict] = []
    for h in result.get("holdings", []):
        rows.append(
            {
                "symbol": _norm_sym(h.get("symbol", "")),
                "quantity": h.get("quantity", 0),
                "type": "crypto",
                "import_source": source,
            }
        )
    return rows


def collect_wallet(
    chain: str,
    address: str,
    *,
    tokenlist: str | None = None,
    base_currency: str = "USD",
) -> tuple[list[dict], list[str], dict]:
    """查询链上地址余额. 返回 (rows, errors, 原始结果).

    errors 为单个代币查询失败等非致命问题; 地址/链非法抛 ValueError,
    tokenlist 缺失抛 FileNotFoundError.
    """
    from . import wallet

    raw = wallet.import_wallet(
        chain, address, tokenlist=tokenlist, base_currency=base_currency
    )
    return wallet_rows(raw), list(raw.get("errors", [])), raw


# ---------------------------------------------------------------------------
# 合并与写入
# ---------------------------------------------------------------------------


def _source_quantities(row: dict) -> dict[str, float]:
    """条目已有的各来源分量表; 兼容旧格式 (无 import_source → 记为空串来源).

    手动录入/IBKR 等无来源条目按 "" 空串分量入账: 后续钱包导入按来源累加
    时不会丢掉原有数量; 条目完全迁入来源记账后仍保持幂等。
    """
    sq = row.get("source_quantities")
    if isinstance(sq, dict):
        return {str(k): float(v or 0) for k, v in sq.items()}
    src = str(row.get("import_source") or "")
    return {src: float(row.get("quantity") or 0)}


def merge_holdings(
    existing: list[dict],
    rows: list[dict],
    mode: str = MODE_APPEND,
    prune_source: str | None = None,
) -> tuple[list[dict], dict[str, list[str]]]:
    """按模式合并持仓, 返回 (合并后 holdings, {added, updated}).

    append:    已存在的代码更新 quantity (row 带 avg_cost 时一并更新, 否则保留原值),
               新代码追加到末尾
    overwrite: 忽略 existing, 全部由 rows 组成

    多来源记账: 带 import_source 的行 (钱包导入) 在条目上维护
    source_quantities {来源: 分量}, quantity 为各分量之和。同一来源重复导入
    只替换该分量 (幂等, 不翻倍); 不同来源 (多链/多地址) 累加分量, 总量相加。

    prune_source: 本次查询完整成功时传入来源键。该来源上次导入、但本次
    已不存在的代码 (余额归零/代币移出 tokenlist) 会被清零并移除, 避免钱包
    清仓后旧持仓永远留在组合里。查询有失败项时不要传 (结果不完整)。
    """
    if mode not in IMPORT_MODES:
        raise ValueError(f"未知导入模式: {mode} (支持: {', '.join(IMPORT_MODES)})")
    normalized = _aggregate_rows([normalize_row(r) for r in rows])
    stats: dict[str, list[str]] = {"added": [], "updated": []}
    if mode == MODE_OVERWRITE:
        stats["added"] = [r["symbol"] for r in normalized]
        return normalized, stats
    merged = [dict(h) for h in existing]
    index: dict[tuple[str, str], int] = {}
    for i, h in enumerate(merged):
        index.setdefault(_merge_key(h), i)
    for r in normalized:
        sym = r["symbol"]
        key = _merge_key(r)
        src = str(r.get("import_source") or "")
        if key in index:
            target = merged[index[key]]
            # 仅当新行带有效 avg_cost 时才覆盖: 上游 (如长桥 cost_price 解析失败)
            # 会写 avg_cost=None, 用 `"avg_cost" in r` 判定会把已手填的成本抹成 None
            if r.get("avg_cost") is not None:
                target["avg_cost"] = r["avg_cost"]
            # 同来源幂等: 只替换该来源分量, 其它来源分量保留, 总量按分量重算。
            # 台账只在条目已入来源记账时延续 (plain→plain 不生成台账);
            # plain 行对台账条目替换 "" 分量, 不把多来源总量打平成单值
            if isinstance(target.get("source_quantities"), dict):
                sq = _source_quantities(target)
                sq[src] = float(r["quantity"] or 0)
                target["source_quantities"] = sq
                target["quantity"] = sum(sq.values())
            else:
                target["quantity"] = r["quantity"]
            stats["updated"].append(sym)
            continue
        # 同代码但来源不同 (手动条目/其它链地址的钱包导入): 累加该来源分量,
        # 不覆盖其它来源。无来源的新行匹配同代码的无来源条目外的所有条目。
        same = next(
            (i for i, h in enumerate(merged) if _norm_sym(h.get("symbol", "")) == sym),
            None,
        )
        if same is not None:
            target = merged[same]
            # 跨来源合并时保留已有成本; 原条目完全没有成本时才用新来源的
            # 成本补全。直接覆盖会把另一来源的成本口径套到合并后的总量上,
            # 完全不处理则会让新来源带的成本静默丢失。
            if target.get("avg_cost") in (None, "") and r.get("avg_cost") is not None:
                target["avg_cost"] = r["avg_cost"]
            sq = _source_quantities(target)
            sq[src] = float(r["quantity"] or 0)
            target["source_quantities"] = sq
            target["quantity"] = sum(sq.values())
            stats["updated"].append(sym)
            continue
        row = dict(r)
        if src:
            row["source_quantities"] = {src: float(r["quantity"] or 0)}
        merged.append(row)
        index[key] = len(merged) - 1
        stats["added"].append(sym)
    if prune_source:
        # 本次查询完整: 该来源上次导入过、但本次结果里没有的代码 → 清零。
        # 若该条目还有来自其它钱包/手动录入的分量, 只清当前来源, 保留其余。
        incoming = {
            r["symbol"]
            for r in normalized
            if str(r.get("import_source") or "") == prune_source
        }
        kept: list[dict] = []
        for h in merged:
            sym = _norm_sym(h.get("symbol", ""))
            if sym in incoming:
                kept.append(h)
                continue
            sq = h.get("source_quantities")
            touched = False
            if isinstance(sq, dict) and prune_source in sq:
                sq[prune_source] = 0.0
                h["quantity"] = sum(float(v or 0) for v in sq.values())
                touched = True
            elif str(h.get("import_source") or "") == prune_source:
                h["quantity"] = 0.0
                touched = True
            if not touched:
                kept.append(h)
            elif float(h.get("quantity") or 0) != 0:
                kept.append(h)
            elif sym not in stats["updated"]:
                stats["updated"].append(sym)
        merged = kept
    return merged, stats


def apply_import(
    rows: list[dict],
    portfolio: str | Path | None = None,
    *,
    mode: str = MODE_APPEND,
    dry_run: bool = False,
    prune_source: str | None = None,
) -> dict[str, Any]:
    """合并并写盘 (导入写盘的唯一入口).

    保留 portfolio.json 中的 base_currency 与其它自定义键。
    dry_run=True 或 rows 为空时不写文件 (written=False)。
    prune_source 见 merge_holdings: 调用方应在来源查询完整成功时传入。
    """
    # 默认路径在调用时解析: 运行期重绑 storage.PORTFOLIO_PATH 后仍生效
    from . import storage as storage_mod

    target = Path(storage_mod.PORTFOLIO_PATH if portfolio is None else portfolio)
    written = False
    # 空 rows 通常表示「无可导入」不写盘; 但带 prune_source 的空结果是
    # 钱包已清仓, 必须允许写入以清理旧持仓。
    if dry_run or (not rows and not prune_source):
        # 不写盘: 合并结果仅用于预览 (统计与总数), 读锁都不必拿
        data: dict = load_portfolio(target) if target.exists() else {}
        merged, stats = merge_holdings(
            data.get("holdings", []), rows, mode, prune_source=prune_source
        )
    else:
        # 锁内读-改-写: 读盘也在临界区内, 与并发的 CLI/页面编辑互不丢失
        # (旧写法 load→merge→save 全量替换, 窗口内的并发写入会被静默覆盖)
        with edit_portfolio(target) as data:
            merged, stats = merge_holdings(
                data.get("holdings", []), rows, mode, prune_source=prune_source
            )
            data["holdings"] = merged
            data.setdefault("base_currency", "CNY")
            written = True
    return {
        "mode": mode,
        "dry_run": bool(dry_run),
        "written": written,
        "added": stats["added"],
        "updated": stats["updated"],
        "total": len(merged),
        "portfolio": str(target),
    }


def merge_watchlist(
    existing: list[dict], rows: list[dict], mode: str = MODE_APPEND
) -> tuple[list[dict], dict[str, list[str]]]:
    """自选导入合并: 返回 (合并后 watchlist 条目, {added, updated}).

    append  已有代码只并 lists (并集) / 补空 note, 阈值等其余字段原样保留;
            新代码追加 —— 重复导入幂等。
    overwrite 忽略现有自选, 全部由本次 rows 组成。

    rows 需为 watchlist_to_rows 的产出形态 ({symbol, lists, note?});
    归一/去重/权威 type 覆写仍由 save_watchlist 统一处理。
    """
    if mode not in (MODE_APPEND, MODE_OVERWRITE):
        raise ValueError(f"未知导入方式: {mode!r}")
    if mode == MODE_OVERWRITE:
        return [dict(r) for r in rows], {
            "added": [r.get("symbol", "") for r in rows],
            "updated": [],
        }
    merged = [dict(e) for e in existing]
    by_sym = {_norm_sym(e.get("symbol", "")): e for e in merged}
    added: list[str] = []
    updated: list[str] = []
    for r in rows:
        sym = _norm_sym(r.get("symbol", ""))
        if not sym:
            continue
        found = by_sym.get(sym)
        if found is None:
            entry = dict(r)
            entry["symbol"] = sym
            merged.append(entry)
            by_sym[sym] = entry
            added.append(sym)
        else:
            # 直接调用方可能传入未归一的 lists (None/逗号字符串): 与
            # load_watchlist/save_watchlist 同口径先转成列表, 否则 None
            # 会让 append 抛 AttributeError, 字符串会被按字符拆开。
            cur = found.get("lists")
            if isinstance(cur, str):
                cur = parse_lists(cur)
            elif not isinstance(cur, list):
                cur = []
            found["lists"] = cur
            for name in r.get("lists") or []:
                if name not in cur:
                    cur.append(name)
            note = r.get("note")
            if note and not found.get("note"):
                found["note"] = note
            updated.append(sym)
    return merged, {"added": added, "updated": updated}
