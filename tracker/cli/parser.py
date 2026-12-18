"""argparse 子命令注册: 每个子命令一个 _add_*_parser.

从 cli/__init__.py 的 build_parser (原 861 行单函数) 拆出, 新增/调整命令时
只需改对应函数。build_parser 只负责顶层解析器与注册顺序。
"""

from __future__ import annotations

import argparse
import importlib

from ..source_order import CRYPTO_SOURCE_PREFERS as CRYPTO_SOURCE_CHOICES
from ..storage import PORTFOLIO_PATH as DEFAULT_PORTFOLIO
from ..watchlist import DEFAULT_WATCHLIST
from ._common import VERSION, months_arg


def _cmd(module: str, name: str):
    """惰性命令代理: argparse 注册阶段不导入子命令模块 (--help 保持轻量)."""

    def _run(args):
        return getattr(importlib.import_module(module, __package__), name)(args)

    _run.__name__ = name
    return _run


def _subparser(
    sub: argparse.ArgumentParser, name: str, help: str = "", **kwargs
) -> argparse.ArgumentParser:
    """统一子命令解析器样板 (默认 RawDescriptionHelpFormatter)."""
    kwargs.setdefault("formatter_class", argparse.RawDescriptionHelpFormatter)
    return sub.add_parser(name, help=help, **kwargs)


def _add_json_arg(p: argparse.ArgumentParser, help: str = "输出 JSON") -> None:
    """注册统一的 --json 开关 (各子命令 help 可覆盖)."""
    p.add_argument("--json", action="store_true", help=help)


def _add_portfolio_arg(
    p: argparse.ArgumentParser, help: str = "portfolio.json 路径"
) -> None:
    p.add_argument("--portfolio", default=str(DEFAULT_PORTFOLIO), help=help)


def _add_watchlist_file_arg(
    p: argparse.ArgumentParser, help: str = "watchlist.json 路径"
) -> None:
    p.add_argument("--watchlist-file", default=str(DEFAULT_WATCHLIST), help=help)


def _add_base_arg(
    p: argparse.ArgumentParser, help: str = "覆盖基础货币, 如 USD"
) -> None:
    p.add_argument("--base", default=None, help=help)


def _add_refresh_arg(
    p: argparse.ArgumentParser, help: str = "忽略缓存强制刷新"
) -> None:
    p.add_argument("--refresh", action="store_true", help=help)


def _add_quote_source_flags(
    p: argparse.ArgumentParser,
    *,
    akshare: bool = True,
    ibkr: bool = True,
    longport: bool = True,
    akshare_help: str = "A股/港股优先走 akshare",
    ibkr_help: str = "优先使用 IBKR 行情 (需 IB Gateway)",
    longport_help: str = "优先使用长桥行情 (需 longport.json)",
) -> None:
    """注册行情源偏好开关 (按子命令需要裁剪)."""
    if akshare:
        p.add_argument("--akshare", action="store_true", help=akshare_help)
    if ibkr:
        p.add_argument("--ibkr", action="store_true", help=ibkr_help)
    if longport:
        p.add_argument("--longport", action="store_true", help=longport_help)


def _add_crypto_source_arg(p: argparse.ArgumentParser) -> None:
    """给子命令注册 --crypto-source (加密货币域取数偏好; 只影响 crypto 代码)."""
    p.add_argument(
        "--crypto-source",
        dest="crypto_source",
        choices=CRYPTO_SOURCE_CHOICES,
        default="auto",
        help="加密货币数据源优先 (默认 auto: Binance→Gate.io→Hyperliquid→yfinance)",
    )


def positive_int(value: str) -> int:
    """正整数校验: --months/--rows/--limit 传 0/负值时给 argparse 类型错误.

    不校验的后果: --rows -1 会被 df.tail(-1) 解释成「除最后一行外全部」
    静默丢最新一根K线; --months 0/-5 会把数据源噪音 (Yahoo "start date
    cannot be after end date") 当错误抛给用户; --limit 0 把参数错误伪装成
    「无匹配结果」。
    """
    try:
        n = int(value)
    except (TypeError, ValueError) as e:
        raise argparse.ArgumentTypeError(f"需为整数: {value!r}") from e
    if n < 1:
        raise argparse.ArgumentTypeError(f"需为正整数 (>=1), 得到: {n}")
    return n


def _add_snapshot_parser(sub: argparse.ArgumentParser) -> None:
    # ---- snapshot ----
    p_snap = _subparser(sub, 
        "snapshot",
        help="组合 + 自选快照",
        epilog=(
            "示例:\n"
            "  tracker snapshot                      # 查看全部持仓 + 自选\n"
            "  tracker snapshot --base USD           # 临时以 USD 为基础货币\n"
            "  tracker snapshot --watchlist 科技 --json  # 仅看「科技」列表并输出 JSON\n"
        ),
    )
    _add_portfolio_arg(p_snap)
    _add_watchlist_file_arg(p_snap, "watchlist.json 路径")
    p_snap.add_argument(
        "--watchlist", default=None, help="只查看某个子自选列表 (默认全部)"
    )
    _add_base_arg(p_snap, "覆盖基础货币, 如 USD")
    _add_quote_source_flags(p_snap)
    _add_crypto_source_arg(p_snap)
    _add_json_arg(p_snap, "输出 JSON")
    p_snap.add_argument(
        "--yield",
        dest="yield_ttm",
        action="store_true",
        help=(
            "自选表附带 TTM 股息率列 "
            "(源顺序沿用「实时行情」链, 6h 缓存)"
        ),
    )
    p_snap.add_argument(
        "--save",
        action="store_true",
        help="同时把本次快照写入历史净值 (同一天重复保存覆盖)",
    )
    p_snap.set_defaults(func=_cmd(".snapshot", "cmd_snapshot"))


def _add_nav_parser(sub: argparse.ArgumentParser) -> None:
    # ---- nav ----
    p_nav = _subparser(sub, 
        "nav",
        help="历史净值 (读取 / 保存今日快照 / 回填)",
        epilog=(
            "示例:\n"
            "  tracker nav                          # 最近 180 天净值\n"
            "  tracker nav --days 30 --json         # 近 30 天, 机器可读\n"
            "  tracker nav --save                   # 保存今日快照\n"
            "  tracker nav --backfill --days 365    # 按当前持仓回填一年\n"
            "  tracker nav --backfill --dry-run     # 只预览, 不写库\n"
            "净值库: <数据目录>/nav_history.db (TRACKER_NAV_DB 可覆盖);\n"
            "回填口径: 当前持仓 × 历史收盘价, 不含历史调仓, 仅供近似参考\n"
            "(A股/港股历史K线为前复权, 历史段市值/盈亏与当时实际值可能有差异)。\n"
        ),
    )
    _add_portfolio_arg(p_nav)
    _add_base_arg(p_nav, "基础货币, 如 USD (默认取持仓文件)")
    p_nav.add_argument(
        "--days",
        type=positive_int,
        default=180,
        help="回看自然日数 / 回填窗口 (默认 180)",
    )
    p_nav.add_argument("--all", action="store_true", help="显示全部历史 (忽略 --days)")
    mode = p_nav.add_mutually_exclusive_group()
    mode.add_argument("--save", action="store_true", help="保存今日快照")
    mode.add_argument("--backfill", action="store_true", help="按当前持仓回填历史")
    p_nav.add_argument("--dry-run", action="store_true", help="回填只预览不写库")
    _add_quote_source_flags(p_nav)
    _add_crypto_source_arg(p_nav)
    _add_json_arg(p_nav, "输出 JSON")
    p_nav.set_defaults(func=_cmd(".nav", "cmd_nav"))


def _add_wallet_nav_parser(sub: argparse.ArgumentParser) -> None:
    # ---- wallet-nav (链上转账回放的钱包净值曲线) ----
    p_wn = _subparser(sub, 
        "wallet-nav",
        help="钱包历史净值曲线 (链上转账回放)",
        epilog=(
            "示例:\n"
            "  tracker wallet-nav eth 0xd8dA...6045\n"
            "  tracker wallet-nav eth 0xd8dA...6045 --days 90 --json\n"
            "  tracker wallet-nav solana H... --days 365 --base CNY\n"
            "  tracker wallet-nav tron T... --crypto-source binance --refresh\n"
            "口径: 用当前余额 + 窗口内链上转账反推每天余额, 再按历史币价与\n"
            "USD→基础货币历史汇率折算; 不含质押/解冻中的 TRX。\n"
            "eth/avalanche/tron/solana 零 API Key 可用; polygon/arbitrum/bsc\n"
            "可能需要在 wallet_history.json 配置 explorer_key 或自定义浏览器。\n"
        ),
    )
    p_wn.add_argument(
        "chain",
        help="链: eth/bsc/polygon/arbitrum/avalanche/tron/solana",
    )
    p_wn.add_argument("address", help="链上地址/公钥")
    _add_portfolio_arg(p_wn)
    _add_base_arg(p_wn, "基础货币 (默认取 portfolio.json 的 base_currency)")
    p_wn.add_argument(
        "--days", type=positive_int, default=180, help="回看自然日数 (默认 180)"
    )
    p_wn.add_argument("--tokenlist", default=None, help="外部 tokenlist JSON (可选)")
    p_wn.add_argument("--config", default=None, help="wallet_history.json 路径")
    p_wn.add_argument(
        "--max-assets",
        type=int,
        default=30,
        help="单次估值最多取多少个资产的历史价 (默认 30, 按当前估值优先保留大头)",
    )
    _add_crypto_source_arg(p_wn)
    _add_refresh_arg(p_wn, "强制刷新历史行情缓存")
    _add_json_arg(p_wn, "输出 JSON")
    p_wn.set_defaults(func=_cmd(".wallet_nav", "cmd_wallet_nav"))


def _add_quote_parser(sub: argparse.ArgumentParser) -> None:
    # ---- quote ----
    p_q = _subparser(sub, 
        "quote",
        help="查询实时行情",
        epilog=(
            "示例:\n"
            "  tracker quote AAPL 600519.SS          # 查询多个代码\n"
            "  tracker quote 0700.HK --akshare       # 港股优先 akshare\n"
            "  tracker quote AAPL --refresh          # 忽略 5min 磁盘缓存/负缓存强制刷新\n"
            "  tracker quote NVDA --json             # JSON 输出\n"
        ),
    )
    p_q.add_argument("symbols", nargs="+", help="Yahoo 代码, 如 AAPL 600519.SS BTC-USD")
    _add_quote_source_flags(p_q)
    _add_crypto_source_arg(p_q)
    _add_refresh_arg(p_q, "忽略 5min 磁盘行情缓存与失败负缓存, 强制重新取数")
    _add_json_arg(p_q)
    p_q.set_defaults(func=_cmd(".quote", "cmd_quote"))


def _add_fundamentals_parser(sub: argparse.ArgumentParser) -> None:
    # ---- fundamentals ----
    p_f = _subparser(sub, 
        "fundamentals",
        help="基本面: 估值快照 / 历史 PE·PB / 最新财报原文链接",
        epilog=(
            "示例:\n"
            "  tracker fundamentals 601398.SS                 # PE/PB/股息率快照\n"
            "  tracker fundamentals AAPL --filings            # 附带最近财报原文链接\n"
            "  tracker fundamentals 0700.HK --history pe --months 60\n"
            "  tracker fundamentals 600519.SS --json          # Agent 机器可读输出\n"
        ),
    )
    p_f.add_argument(
        "symbols",
        nargs="+",
        metavar="<代码>",
        help="股票代码, 如 601398.SS / 1398 / 0700.HK / AAPL",
    )
    p_f.add_argument(
        "--history",
        choices=("pe", "pb"),
        help="附带历史估值曲线 (A股/港股/美股; 默认不取)",
    )
    p_f.add_argument(
        "--months",
        type=positive_int,
        default=36,
        help="历史曲线范围 (月, 默认 36; 仅 --history 时生效)",
    )
    p_f.add_argument(
        "--filings",
        action="store_true",
        help="附带最近财报官方原文链接",
    )
    _add_refresh_arg(p_f, "忽略估值/财报/历史缓存, 强制重新取数")
    _add_json_arg(p_f, "输出 JSON")
    p_f.set_defaults(func=_cmd(".fundamentals", "cmd_fundamentals"))


def _add_watchlist_parser(sub: argparse.ArgumentParser) -> None:
    # ---- watchlist ----
    p_w = _subparser(sub, 
        "watchlist",
        help="自选股管理 (list/add/remove) 与阈值提醒",
        epilog=(
            "示例:\n"
            "  tracker watchlist list                          # 查看全部自选 + 行情\n"
            "  tracker watchlist triggered                     # 只输出到达阈值的自选\n"
            "  tracker watchlist triggered --json              # JSON: triggered 数组\n"
            "  tracker watchlist list --no-quotes             # 仅展示配置\n"
            "  tracker watchlist add AAPL --list 科技 --name 苹果 --upper1 250\n"
            "  tracker watchlist add 600519.SS --list 白酒 --lower1 1500\n"
            "  tracker watchlist add 600036.SS --metric pb --upper1 1.2 --lower1 0.8\n"
            "  tracker watchlist add AAPL --metric mcap --upper1 4000000000000\n"
            "  tracker watchlist add 601398.SS --metric dividend_yield --lower1 4\n"
            "  tracker watchlist list --yield            # 附带 TTM 股息率列\n"
            "  tracker watchlist add AAPL --clear-upper2 --clear-lower2  # 清空阈值\n"
            "  tracker watchlist remove AAPL --list 科技       # 仅从「科技」列表移除\n"
            "  tracker watchlist import-longport --dry-run     # 预览长桥自选导入\n"
            "  tracker watchlist import-longport --overwrite   # 覆盖现有自选\n"
        ),
    )
    p_w.add_argument(
        "action",
        nargs="?",
        choices=["list", "add", "remove", "import-longport", "triggered"],
        default="list",
    )
    p_w.add_argument("symbols", nargs="*", help="add/remove 的目标代码")
    p_w.add_argument(
        "--file", default=str(DEFAULT_WATCHLIST), help="watchlist.json 路径"
    )
    p_w.add_argument(
        "--list",
        dest="wl_list",
        default=None,
        help="所属列表名 (add 时指定 / list 时过滤)",
    )
    p_w.add_argument("--upper1", type=float, help="上限 I (必须为正数)")
    p_w.add_argument("--upper2", type=float, help="上限 II (必须为正数)")
    p_w.add_argument("--lower1", type=float, help="下限 I (必须为正数)")
    p_w.add_argument("--lower2", type=float, help="下限 II (必须为正数)")
    for _flag, _label in (
        ("--clear-upper1", "上限 I"),
        ("--clear-upper2", "上限 II"),
        ("--clear-lower1", "下限 I"),
        ("--clear-lower2", "下限 II"),
    ):
        p_w.add_argument(
            _flag,
            dest=_flag[2:].replace("-", "_"),
            action="store_true",
            help=f"清除{_label} (置空, 与 {_flag.replace('clear-', '')} 互斥)",
        )
    p_w.add_argument(
        "--metric",
        choices=["price", "pb", "mcap", "dividend_yield"],
        default=None,
        help=(
            "阈值基准指标: price=现价 (默认) / pb=市净率 / mcap=总市值 / "
            "dividend_yield=TTM 股息率 (阈值按百分数, 如 4.5)"
        ),
    )
    p_w.add_argument("--name", help="显示名称 (如 苹果); 不填则沿用行情返回的名称")
    p_w.add_argument("--note", help="备注")
    _add_quote_source_flags(p_w)
    _add_crypto_source_arg(p_w)
    p_w.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="import-longport: 仅预览, 不写入",
    )
    p_w.add_argument(
        "--overwrite",
        action="store_true",
        help="import-longport: 清空现有自选后写入",
    )
    _add_json_arg(p_w, "输出 JSON")
    p_w.add_argument(
        "--no-quotes", action="store_true", help="list 时不拉行情, 仅展示配置"
    )
    p_w.add_argument(
        "--yield",
        dest="yield_ttm",
        action="store_true",
        help=(
            "list 时附带 TTM 股息率列 "
            "(源顺序沿用「实时行情」链, 6h 缓存)"
        ),
    )
    p_w.set_defaults(func=_cmd(".watchlist", "cmd_watchlist"))

def _add_portfolio_parser(sub: argparse.ArgumentParser) -> None:
    # ---- portfolio ----
    p_p = _subparser(sub, 
        "portfolio",
        help="持仓管理 (list/add/remove/set-base)",
        epilog=(
            "示例:\n"
            "  tracker portfolio list                            # 列出持仓\n"
            "  tracker portfolio add AAPL --quantity 10 --avg-cost 180\n"
            "  tracker portfolio add 0700.HK --quantity 100 --avg-cost 330\n"
            "  tracker portfolio remove AAPL                     # 删除持仓\n"
            "  tracker portfolio set-base USD                     # 设置基础货币\n"
        ),
    )
    p_p.add_argument(
        "action",
        nargs="?",
        choices=["list", "add", "remove", "set-base"],
        default="list",
    )
    p_p.add_argument("symbols", nargs="*", help="add/remove 的目标代码")
    _add_portfolio_arg(p_p, "portfolio.json 路径")
    p_p.add_argument("--quantity", type=float, help="持仓数量 (add 时必填)")
    p_p.add_argument("--avg-cost", type=float, help="成本价 (当地货币, add 时可选)")
    p_p.add_argument(
        "--currency",
        help="基础货币 (set-base 时指定, 如 CNY/USD); 也可作为位置参数: set-base USD",
    )
    _add_json_arg(p_p, "输出 JSON")
    p_p.set_defaults(func=_cmd(".portfolio", "cmd_portfolio"))

def _add_report_parser(sub: argparse.ArgumentParser) -> None:
    # ---- report ----
    p_r = _subparser(sub, 
        "report",
        help="导出自选监控阈值报告 (md/csv/json)",
        epilog=(
            "示例:\n"
            "  tracker report -f md                    # 终端打印 Markdown 报告\n"
            "  tracker report -f csv -o report.csv     # 导出 CSV 文件\n"
            "  tracker report -f json -w 科技           # 仅「科技」列表, JSON 输出\n"
            "  tracker report -f md --sort severity     # 按严重度排序\n"
        ),
    )
    p_r.add_argument(
        "--format",
        "-f",
        choices=["md", "csv", "json"],
        default="md",
        help="输出格式 (默认 md)",
    )
    p_r.add_argument(
        "--watchlist", "-w", default=None, help="只导出某个子自选列表 (默认全部)"
    )
    p_r.add_argument(
        "--file", default=str(DEFAULT_WATCHLIST), help="watchlist.json 路径"
    )
    p_r.add_argument(
        "--sort",
        choices=["default", "severity", "change_desc", "change_asc"],
        default="default",
        help="列表内排序方式",
    )
    _add_quote_source_flags(p_r)
    _add_crypto_source_arg(p_r)
    p_r.add_argument(
        "--output", "-o", default=None, help="输出文件路径 (缺省打印到终端)"
    )
    p_r.set_defaults(func=_cmd(".report", "cmd_report"))

def _add_export_parser(sub: argparse.ArgumentParser) -> None:
    # ---- export ----
    p_e = _subparser(sub, 
        "export",
        help="导出投资组合快照为 CSV/JSON/Markdown 报表",
        epilog=(
            "示例:\n"
            "  tracker export -f json -o snapshot.json   # 导出完整快照 JSON\n"
            "  tracker export -f csv -o holdings.csv      # 导出持仓 CSV\n"
            "  tracker export -f md -o snapshot.md         # 导出 Markdown 报表\n"
            "  tracker export -f md --base USD            # 临时以 USD 为基础货币\n"
        ),
    )
    p_e.add_argument(
        "--format",
        "-f",
        choices=["csv", "json", "md"],
        default="json",
        help="输出格式 (默认 json)",
    )
    _add_portfolio_arg(p_e, "portfolio.json 路径")
    _add_watchlist_file_arg(p_e, "watchlist.json 路径")
    p_e.add_argument(
        "--watchlist", "-w", default=None, help="只导出某个子自选列表 (默认全部)"
    )
    _add_base_arg(p_e, "覆盖基础货币, 如 USD")
    _add_quote_source_flags(p_e)
    _add_crypto_source_arg(p_e)
    p_e.add_argument(
        "--output", "-o", default=None, help="输出文件路径 (缺省打印到终端)"
    )
    p_e.set_defaults(func=_cmd(".export", "cmd_export"))

def _add_fx_parser(sub: argparse.ArgumentParser) -> None:
    # ---- fx ----
    p_fx = _subparser(sub, 
        "fx",
        help="汇率查询",
        epilog=(
            "示例:\n"
            "  tracker fx USD                       # 1 USD 兑常用币种\n"
            "  tracker fx USD CNY HKD --json        # 指定币种 + JSON 输出\n"
            "  tracker fx CNY --ibkr                # 使用 IBKR 汇率\n"
        ),
    )
    p_fx.add_argument("base", help="基础货币, 如 USD")
    p_fx.add_argument("currencies", nargs="*", help="目标货币, 缺省常用币种")
    _add_quote_source_flags(
        p_fx,
        akshare=False,
        ibkr_help="优先使用 IBKR 汇率",
        longport_help="预留: 长桥暂不支持汇率",
    )
    _add_json_arg(p_fx)
    p_fx.set_defaults(func=_cmd(".fx", "cmd_fx"))

def _add_history_parser(sub: argparse.ArgumentParser) -> None:
    # ---- history ----
    p_h = _subparser(sub, 
        "history",
        help="历史价格 (近 N 个月)",
        epilog=(
            "示例:\n"
            "  tracker history AAPL                  # 近 12 个月日线\n"
            "  tracker history 600519.SS --months 24  # 近 24 个月\n"
            "  tracker history AAPL --json            # JSON 输出\n"
        ),
    )
    p_h.add_argument("symbol")
    p_h.add_argument("--months", type=positive_int, default=12)
    p_h.add_argument(
        "--rows", type=positive_int, default=10, help="表格模式打印最近 N 行"
    )
    _add_quote_source_flags(p_h)
    _add_crypto_source_arg(p_h)
    _add_json_arg(p_h)
    p_h.set_defaults(func=_cmd(".history", "cmd_history"))

def _add_kline_parser(sub: argparse.ArgumentParser) -> None:
    # ---- kline ----
    p_k = _subparser(sub, 
        "kline",
        help="K线蜡烛图 (交互式 HTML 或 PNG, 含成交量/均线)",
        epilog=(
            "示例:\n"
            "  tracker kline AAPL                              # 日K + 成交量 + MA5/20/60\n"
            "  tracker kline 600519.SS --period weekly         # 周K\n"
            "  tracker kline AAPL --ma 10,30 --refresh          # 自定义均线 + 强制刷新\n"
            "  tracker kline AAPL --no-volume --open            # 无成交量 + 浏览器打开\n"
            "  tracker kline 0700.HK --ratio NPN.JO             # 比值K线: 腾讯 ÷ 南非报业\n"
            "  tracker kline 0700.HK --ratio NPN.JO --ratio-fx  # 跨币种按历史汇率调整\n"
            "  tracker kline AAPL --png                         # 导出 PNG (var/kline_AAPL.png)\n"
        ),
    )
    p_k.add_argument(
        "symbol",
        help="Yahoo 代码或名称片段 (非法代码自动搜索回退), 如 AAPL 0700.HK 腾讯",
    )
    p_k.add_argument(
        "--months", type=positive_int, default=12, help="拉取近 N 个月日线"
    )
    p_k.add_argument(
        "--period",
        choices=["daily", "weekly", "monthly"],
        default="daily",
        help="K线周期 (默认日K)",
    )
    p_k.add_argument(
        "--ma", default="5,20,60", help="均线周期, 逗号分隔 (如 5,10,20,60)"
    )
    p_k.add_argument("--no-volume", action="store_true", help="隐藏成交量副图")
    p_k.add_argument(
        "--ratio",
        metavar="DENOMINATOR",
        default=None,
        help="比值K线: 当前代码为分子、该代码为分母 (如 AAPL --ratio MSFT), "
        "把两者收盘/开高低比值画成蜡烛图",
    )
    p_k.add_argument(
        "--ratio-fx",
        action="store_true",
        help="比值K线跨币种时按历史汇率统一口径 (默认直接看原币比值)",
    )
    _add_refresh_arg(p_k, "忽略缓存强制刷新")
    _add_quote_source_flags(p_k)
    _add_crypto_source_arg(p_k)
    p_k.add_argument(
        "--output",
        "-o",
        default=None,
        help="输出路径 (默认 var/kline_<代码>.html; .png 结尾自动输出 PNG)",
    )
    p_k.add_argument(
        "--png",
        action="store_true",
        help="输出 PNG 图片 (默认 var/kline_<代码>.png; 也可用 -o 文件名.png)",
    )
    p_k.add_argument(
        "--open",
        dest="open_browser",
        action="store_true",
        help="生成后自动在浏览器打开",
    )
    _add_json_arg(p_k, "输出 JSON 数据 (不生成图表)")
    p_k.set_defaults(func=_cmd(".kline", "cmd_kline"))

def _add_calendar_parser(sub: argparse.ArgumentParser) -> None:
    # ---- calendar ----
    p_cal = _subparser(sub, 
        "calendar",
        help="组合/自选的财报与重大事件日历 (默认本月+下月)",
        epilog=(
            "示例:\n"
            "  tracker calendar                       # 持仓+自选, 本月+下月\n"
            "  tracker calendar --months 3 --json     # 未来三个月, JSON 输出\n"
            "  tracker calendar --watchlist 科技       # 组合持仓 + 「科技」列表\n"
            "  tracker calendar AAPL 0700.HK 600519.SS # 指定代码\n"
            "  tracker calendar --refresh             # 忽略 6h/24h 缓存强制刷新\n"
            "  tracker calendar --longport            # 开长桥兜底 (需已 longport-login)\n"
            "  tracker calendar --ics -o cal.ics      # 导出 iCalendar, 导入本地日历\n"
            "  tracker calendar --ics > cal.ics       # 也可直接重定向 stdout\n"
        ),
    )
    p_cal.add_argument(
        "symbols", nargs="*", help="代码列表 (缺省 = 持仓+自选全部), 如 AAPL 600519.SS"
    )
    _add_portfolio_arg(p_cal)
    _add_watchlist_file_arg(p_cal, "watchlist.json 路径")
    p_cal.add_argument(
        "--watchlist",
        default=None,
        help="自选部分只看某个列表 (组合持仓始终包含; 缺省: 全部自选)",
    )
    p_cal.add_argument(
        "--months",
        type=months_arg,
        default=2,
        help="从本月起的自然月数 1..12 (默认 2 = 本月+下月)",
    )
    _add_refresh_arg(p_cal, "忽略缓存强制刷新")
    p_cal.add_argument(
        "--longport",
        action="store_true",
        help="开启长桥日历兜底 (yfinance/akshare 拿不到时补; 需已 longport-login)"
    )
    p_cal.add_argument(
        "--ics",
        action="store_true",
        help="输出 iCalendar (.ics) 文本, 可导入 Apple/Google/Outlook 日历",
    )
    p_cal.add_argument(
        "-o", "--output", default=None, help="与 --ics 配合, 写入文件 (缺省打印到 stdout)"
    )
    _add_json_arg(p_cal, "输出 JSON")
    p_cal.set_defaults(func=_cmd(".calendar", "cmd_calendar"))

def _add_search_parser(sub: argparse.ArgumentParser) -> None:
    # ---- search ----
    p_s = _subparser(sub, 
        "search",
        help="代码/名称搜索 → 规范代码 (可直接喂 kline/compare/quote)",
        epilog=(
            "示例:\n"
            "  tracker search 700                    # 纯数字: 补零命中港股 0700.HK\n"
            "  tracker search 茅台 --json            # 中文名, JSON 输出\n"
            "  tracker search AAPL --exact           # 宽松输入→唯一最佳匹配\n"
            "  tracker search 腾讯 | jq -r '.results[0].code'  # 结果直接喂 kline\n"
        ),
    )
    p_s.add_argument("query", help="代码片段 / 中文名 / 英文名, 如 700 腾讯 maotai")
    p_s.add_argument(
        "--limit", type=positive_int, default=10, help="最多返回条数 (默认 10)"
    )
    p_s.add_argument(
        "--exact",
        action="store_true",
        help="宽松解析: 合法代码直接归一, 其余取最佳匹配 (≤1 条/次)",
    )
    _add_json_arg(p_s, "输出 JSON (results[].code 可直接喂取数命令)")
    p_s.set_defaults(func=_cmd(".search", "cmd_search"))

def _add_compare_parser(sub: argparse.ArgumentParser) -> None:
    # ---- compare ----
    p_cmp = _subparser(sub, 
        "compare",
        help="多股走势/市值对比 (--metric mcap 切市值; --json 出序列, 默认出交互式 HTML/PNG)",
        epilog=(
            "示例:\n"
            "  tracker compare AAPL 0700.HK 600519.SS          # 归一化对比 (起点=100)\n"
            "  tracker compare AAPL NVDA --months 6 --period weekly\n"
            "  tracker compare AAPL 0700.HK --raw               # 不归一化 (各代码原币种)\n"
            "  tracker compare AAPL NVDA --json                 # JSON: 每代码归一化序列+涨跌\n"
            "  tracker compare 601155.SS 1030.HK --ratio 601155.SS 1030.HK\n"
            "                                                 # 额外画比例线 (默认原币比值; --ratio-fx 汇率调整)\n"
            "  tracker compare 0700.HK 600519.SS --metric mcap  # 市值对比 (统一折算基础货币)\n"
            "  tracker compare AAPL NVDA --metric mcap --currency USD  # 市值对比指定折算币种\n"
            "  tracker compare AAPL NVDA --png                  # 导出 PNG 对比图\n"
        ),
    )
    p_cmp.add_argument(
        "symbols", nargs="+", help="2+ 个代码/名称片段 (宽松输入, 自动搜索回退)"
    )
    p_cmp.add_argument(
        "--months", type=positive_int, default=12, help="对比近 N 个月 (默认 12)"
    )
    p_cmp.add_argument(
        "--period",
        choices=["daily", "weekly", "monthly"],
        default="daily",
        help="周期 (默认日K)",
    )
    p_cmp.add_argument(
        "--metric",
        choices=["price", "mcap"],
        default="price",
        help="对比指标: price=收盘价 (默认); mcap=历史市值 (A股用东财历史总市值, "
        "其余市场用历史股本×收盘价, 缺失时按当前市值近似; crypto/指数无市值语义)",
    )
    p_cmp.add_argument(
        "--raw", action="store_true", help="不归一化, 直接画各代码原币种收盘价"
    )
    p_cmp.add_argument(
        "--ratio",
        nargs=2,
        metavar=("分子", "分母"),
        default=None,
        help="额外画比例线: 两代码收盘价相除 (需在对比代码中), 如 --ratio 601155.SS 1030.HK",
    )
    p_cmp.add_argument(
        "--ratio-fx",
        action="store_true",
        help="比例线按历史汇率调整 (跨币种时把分母换算成分子币种; 默认关闭; 市值模式已统一币种, 无需此开关)",
    )
    p_cmp.add_argument(
        "--currency",
        metavar="币种",
        default=None,
        help="市值对比 (--metric mcap) 统一折算币种 (默认组合基础货币, 如 CNY/USD)",
    )
    _add_quote_source_flags(p_cmp)
    _add_refresh_arg(p_cmp, "忽略 K线/市值/基本面/汇率缓存与负缓存, 强制重新取数")
    _add_crypto_source_arg(p_cmp)
    p_cmp.add_argument(
        "--output",
        "-o",
        default=None,
        help="输出路径 (默认 var/compare_<代码>.html; .png 结尾自动输出 PNG)",
    )
    p_cmp.add_argument(
        "--png",
        action="store_true",
        help="输出 PNG 图片 (默认 var/compare_<代码>.png)",
    )
    p_cmp.add_argument(
        "--open",
        dest="open_browser",
        action="store_true",
        help="生成后自动在浏览器打开",
    )
    _add_json_arg(p_cmp, "输出 JSON (每代码归一化序列 + 区间涨跌)")
    p_cmp.set_defaults(func=_cmd(".compare", "cmd_compare"))

def _add_index_kline_parser(sub: argparse.ArgumentParser) -> None:
    # ---- index-kline ----
    p_ik = _subparser(sub, 
        "index-kline",
        help="宏观/风险指数K线 (IX.<KEY>, 独立于股票 kline)",
        epilog=(
            "示例:\n"
            "  tracker index-kline IX.DXY --months 12\n"
            "  tracker index-kline IX.VIX --period weekly --json\n"
            "  tracker index-kline IX.GOLDSILVER --months 24\n"
            "  tracker index-kline IX.URANIUM --months 60\n"
            "  tracker index-kline IX.CSI300 --list\n"
            "  tracker index-kline IX.DXY --png                 # 导出 PNG\n"
        ),
    )
    p_ik.add_argument(
        "symbol",
        nargs="?",
        default=None,
        help="指数代码 IX.<KEY>, 如 IX.DXY / IX.VIX / IX.URANIUM / IX.CSI300",
    )
    p_ik.add_argument("--list", action="store_true", help="列出已收录指数目录")
    p_ik.add_argument(
        "--months", type=positive_int, default=12, help="拉取近 N 个月日线"
    )
    p_ik.add_argument(
        "--period",
        choices=["daily", "weekly", "monthly"],
        default="daily",
        help="K线周期 (默认日K)",
    )
    p_ik.add_argument(
        "--ma", default="5,20,60", help="均线周期, 逗号分隔 (如 5,10,20,60)"
    )
    p_ik.add_argument(
        "--volume", action="store_true", help="显示成交量副图 (指数一般无意义)"
    )
    _add_refresh_arg(p_ik, "忽略缓存强制刷新")
    p_ik.add_argument(
        "--output",
        "-o",
        default=None,
        help="输出路径 (默认 var/index_kline_<代码>.html; .png 结尾自动输出 PNG)",
    )
    p_ik.add_argument(
        "--png",
        action="store_true",
        help="输出 PNG 图片 (默认 var/index_kline_<代码>.png)",
    )
    p_ik.add_argument(
        "--open",
        dest="open_browser",
        action="store_true",
        help="生成后自动在浏览器打开",
    )
    _add_json_arg(p_ik, "输出 JSON 数据 (不生成图表)")
    p_ik.set_defaults(func=_cmd(".index_kline", "cmd_index_kline"))

def _add_import_parser(sub: argparse.ArgumentParser) -> None:
    # ---- import ----
    p_imp = _subparser(sub, 
        "import",
        help="统一持仓导入 (ibkr / wallet / file)",
        epilog=(
            "导入方式: 默认追加合并 (按代码更新数量/成本, 新代码追加, 其余持仓保留);\n"
            "          --overwrite 覆盖全部持仓。\n"
            "示例:\n"
            "  tracker import ibkr --dry-run                     # 预览 IBKR 账户持仓\n"
            "  tracker import ibkr --mode live --overwrite       # 实盘账户, 覆盖写入\n"
            "  tracker import wallet eth 0xd8dA... --dry-run     # 预览链上余额\n"
            "  tracker import wallet bsc 0x... --base-currency USDT\n"
            "  tracker import file 持仓.csv                       # 券商导出文件追加导入\n"
            "  tracker import file 持仓.xlsx --overwrite --json\n"
            "  tracker import ibkr --dry-run                     # 预览 IBKR 账户持仓\n"
            "  tracker import ibkr --mode live --overwrite       # 实盘账户, 覆盖写入\n"
            "  tracker import longport --dry-run                 # 预览长桥账户持仓\n"
        ),
    )
    imp_sub = p_imp.add_subparsers(dest="source", metavar="<来源>", required=True)

    p_i_ibkr = _subparser(imp_sub, 
        "ibkr",
        help="从 IB Gateway 账户导入持仓",
        epilog=(
            "示例:\n"
            "  tracker import ibkr --dry-run          # 仅预览\n"
            "  tracker import ibkr --mode paper       # 模拟账户 (端口 4002)\n"
            "  tracker import ibkr --overwrite        # 覆盖全部持仓\n"
        ),
    )
    _add_portfolio_arg(p_i_ibkr, "portfolio.json 路径")
    p_i_ibkr.add_argument(
        "--mode",
        choices=["paper", "live"],
        default=None,
        help="Gateway API 模式: paper 模拟(4002) / live 实盘(4001); 缺省用配置",
    )
    p_i_ibkr.add_argument(
        "--overwrite", action="store_true", help="覆盖全部持仓 (缺省追加合并)"
    )
    p_i_ibkr.add_argument("--dry-run", action="store_true", help="仅预览, 不写入")
    _add_json_arg(p_i_ibkr, "输出 JSON")
    p_i_ibkr.set_defaults(func=_cmd(".importer", "cmd_import"))

    p_i_lp = _subparser(imp_sub, 
        "longport",
        help="从长桥账户导入持仓 (OAuth 登录或 API Key)",
        epilog=(
            "示例:\n"
            "  tracker import longport --dry-run       # 仅预览\n"
            "  tracker import longport --overwrite     # 覆盖全部持仓\n"
            "登录方式: tracker longport-login 发起 OAuth 浏览器授权 (token 自动缓存刷新);\n"
            "或 longport.json 配置 auth=apikey 与 app_key/app_secret/access_token。"
        ),
    )
    _add_portfolio_arg(p_i_lp, "portfolio.json 路径")
    p_i_lp.add_argument(
        "--overwrite", action="store_true", help="覆盖全部持仓 (缺省追加合并)"
    )
    p_i_lp.add_argument("--dry-run", action="store_true", help="仅预览, 不写入")
    _add_json_arg(p_i_lp, "输出 JSON")
    p_i_lp.set_defaults(func=_cmd(".importer", "cmd_import"))

    p_i_wallet = _subparser(imp_sub, 
        "wallet",
        help="从链上地址导入加密资产 (轻钱包: tokenlist + balanceOf)",
        epilog=(
            "支持链: eth, bsc, polygon, arbitrum, avalanche, tron, solana\n"
            "示例:\n"
            "  tracker import wallet eth 0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045\n"
            "  tracker import wallet bsc 0x... --base-currency USDT --dry-run\n"
            "  tracker import wallet tron TQxxxxxxxx... --dry-run\n"
            "  tracker import wallet solana Hxxxxxxxx... --dry-run\n"
        ),
    )
    p_i_wallet.add_argument(
        "chain", help="链名称: eth / bsc / polygon / arbitrum / avalanche / tron / solana"
    )
    p_i_wallet.add_argument(
        "address", help="链上地址 (EVM: 0x+40位hex; TRON: 'T'开头; Solana: base58 公钥)"
    )
    _add_portfolio_arg(p_i_wallet, "portfolio.json 路径")
    p_i_wallet.add_argument(
        "--tokenlist", default=None, help="外部 tokenlist JSON 路径 (覆盖内置列表)"
    )
    p_i_wallet.add_argument(
        "--base-currency", default="USD", help="计价货币 (默认 USD)"
    )
    p_i_wallet.add_argument(
        "--overwrite", action="store_true", help="覆盖全部持仓 (缺省追加合并)"
    )
    p_i_wallet.add_argument("--dry-run", action="store_true", help="仅查询预览, 不写入")
    _add_json_arg(p_i_wallet, "输出 JSON")
    p_i_wallet.set_defaults(func=_cmd(".importer", "cmd_import"))

    p_i_file = _subparser(imp_sub, 
        "file",
        help="从券商导出文件导入 (A股 CSV/Excel)",
        epilog=(
            "示例:\n"
            "  tracker import file 持仓.csv                  # 追加合并\n"
            "  tracker import file 持仓.xlsx --overwrite     # 覆盖全部持仓\n"
            "  tracker import file 持仓.csv --dry-run        # 仅解析预览\n"
        ),
    )
    p_i_file.add_argument("file", help="券商导出的持仓文件路径 (CSV/Excel)")
    _add_portfolio_arg(p_i_file, "portfolio.json 路径")
    p_i_file.add_argument(
        "--overwrite", action="store_true", help="覆盖全部持仓 (缺省追加合并)"
    )
    p_i_file.add_argument("--dry-run", action="store_true", help="仅预览, 不写入")
    _add_json_arg(p_i_file, "输出 JSON")
    p_i_file.set_defaults(func=_cmd(".importer", "cmd_import"))

def _add_sync_parser(sub: argparse.ArgumentParser) -> None:
    # ---- sync (兼容入口, 已并入 import ibkr) ----
    p_sync = _subparser(sub, 
        "sync",
        help="从 IB Gateway 账户同步持仓 (已并入 import ibkr)",
        epilog=(
            "示例:\n"
            "  tracker sync --dry-run                # 预览同步结果, 不写入\n"
            "  tracker sync --mode paper             # 模拟账户 (端口 4002)\n"
            "  tracker sync --mode live --json       # 实盘账户 + JSON 输出\n"
            "  tracker sync --overwrite              # 覆盖全部持仓 (缺省追加合并)\n"
        ),
    )
    _add_portfolio_arg(p_sync)
    p_sync.add_argument("--dry-run", action="store_true", help="仅预览, 不写入")
    p_sync.add_argument(
        "--mode",
        choices=["paper", "live"],
        default=None,
        help="Gateway API 模式: paper 模拟(4002) / live 实盘(4001); 缺省用配置",
    )
    p_sync.add_argument(
        "--append",
        action="store_true",
        help="追加合并 (按代码更新/新增) — 缺省行为, 保留兼容旧调用",
    )
    p_sync.add_argument(
        "--overwrite",
        action="store_true",
        help="覆盖全部持仓 (清空后重写)",
    )
    _add_json_arg(p_sync)
    p_sync.set_defaults(func=_cmd(".sync", "cmd_sync"))

def _add_longport_login_parser(sub: argparse.ArgumentParser) -> None:
    # ---- longport-login (长桥 OAuth 登录引导) ----
    p_lp = _subparser(sub, 
        "longport-login",
        help="发起长桥 OAuth 登录 (浏览器授权, token 自动缓存与刷新)",
        epilog=(
            "前置: longport.json 已配置有效 client_id (OAuth 客户端注册见 longport.example.json)。\n"
            "授权成功后 token 缓存于 ~/.longbridge/openapi/tokens/<client_id> (新 SDK),\n"
            "旧 longport SDK 环境使用 ~/.longport/openapi/tokens/<client_id>, 自动刷新,\n"
            "之后 import longport / --longport 行情即可用, 无需重复登录。"
        ),
    )
    _add_json_arg(p_lp, "JSON 模式: 不自动开浏览器, 只输出授权 URL (status.ok)")
    p_lp.add_argument(
        "--output",
        "-o",
        default=None,
        help="--json 时把授权 URL 写入指定文件 (供脚本消费)",
    )
    p_lp.set_defaults(func=_cmd(".longport_login", "cmd_longport_login"))

def _add_eodhd_parser(sub: argparse.ArgumentParser) -> None:
    # ---- eodhd (BYOK 付费源: 配置状态 + 连通性自检) ----
    p_eod = _subparser(sub, 
        "eodhd",
        help="EODHD BYOK 配置状态与连通性自检 (token 自备, 可选付费源)",
        epilog=(
            "配置: 数据目录 eodhd.json (或 env EODHD_CONFIG 指定路径),\n"
            "token 也可用 env TRACKER_EODHD_TOKEN 注入 (优先级更高)。\n"
            "示例:\n"
            "  tracker eodhd status                 # 查看是否可用 / token 掩码\n"
            "  tracker eodhd status --json          # 机器可读\n"
            "  tracker eodhd test AAPL 0700.HK      # 实际打一次行情 + 最近 7 天历史 + 基本面\n"
            "  tracker eodhd test AAPL --json\n"
        ),
    )
    p_eod.add_argument(
        "action", nargs="?", choices=["status", "test"], default="status"
    )
    p_eod.add_argument("symbols", nargs="*", help="test 的目标代码 (可多个)")
    p_eod.add_argument(
        "--config", default=None, help="eodhd.json 路径 (默认数据目录/eodhd.json)"
    )
    _add_json_arg(p_eod, "输出 JSON")
    p_eod.set_defaults(func=_cmd(".eodhd", "cmd_eodhd"))

def _add_import_wallet_parser(sub: argparse.ArgumentParser) -> None:
    # ---- import-wallet (兼容入口, 已并入 import wallet) ----
    p_wallet = _subparser(sub, 
        "import-wallet",
        help="从链上地址导入加密资产 (已并入 import wallet)",
        epilog=(
            "支持链: eth, bsc, polygon, arbitrum, avalanche, tron, solana\n"
            "示例:\n"
            "  tracker import-wallet eth 0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045\n"
            "  tracker import-wallet bsc 0x... --base-currency USDT\n"
            "  tracker import-wallet tron T... --add --json\n"
            "  tracker import-wallet solana H... --json               # 仅查询不写入 (缺省)\n"
            "  tracker import-wallet polygon 0x... --tokenlist my_tokens.json --add\n"
        ),
    )
    p_wallet.add_argument(
        "chain", help="链名称: eth / bsc / polygon / arbitrum / avalanche / tron / solana"
    )
    p_wallet.add_argument(
        "address", help="链上地址 (EVM: 0x+40位hex; TRON: 'T'开头; Solana: base58 公钥)"
    )
    _add_portfolio_arg(p_wallet, "portfolio.json 路径")
    p_wallet.add_argument(
        "--tokenlist", default=None, help="外部 tokenlist JSON 路径 (覆盖内置列表)"
    )
    p_wallet.add_argument("--base-currency", default="USD", help="计价货币 (默认 USD)")
    # --add 与 --overwrite 必须互斥: 不同现时 wallet.py 里 --overwrite 静默
    # 胜出, 用户意图「追加」实际执行「覆盖全部持仓」, 且摘要无任何迹象
    p_wallet_mode = p_wallet.add_mutually_exclusive_group()
    p_wallet_mode.add_argument(
        "--add", action="store_true", help="将余额追加写入 portfolio.json"
    )
    p_wallet_mode.add_argument(
        "--overwrite",
        action="store_true",
        help="覆盖全部持仓 (与 --add 互斥, 指定即写入)",
    )
    _add_json_arg(p_wallet, "输出 JSON")
    p_wallet.set_defaults(func=_cmd(".wallet", "cmd_import_wallet"))

def _add_cache_parser(sub: argparse.ArgumentParser) -> None:
    # ---- cache ----
    p_c = _subparser(sub, 
        "cache",
        help="行情磁盘缓存管理",
        epilog=(
            "示例:\n"
            "  tracker cache info          # 查看缓存统计\n"
            "  tracker cache clear         # 清空行情缓存\n"
            "  tracker cache prune         # 清理当前持仓/自选之外的孤儿缓存\n"
            "  tracker cache gc            # 清理损坏/过期/旧源签名的无效缓存\n"
            "  tracker cache prune --dry-run\n"
            "  tracker cache gc --dry-run\n"
            "  tracker cache info --json   # JSON 输出\n"
        ),
    )
    p_c.add_argument(
        "action",
        nargs="?",
        choices=["info", "clear", "prune", "gc"],
        default="info",
    )
    p_c.add_argument(
        "--dry-run", action="store_true", help="prune/gc 时只展示将删除的条目"
    )
    _add_json_arg(p_c)
    p_c.set_defaults(func=_cmd(".cache", "cmd_cache"))


def _add_warm_parser(sub: argparse.ArgumentParser) -> None:
    # ---- warm ----
    p_w = _subparser(sub, 
        "warm",
        help="主动预热/保温行情、汇率与财经日历缓存",
        epilog=(
            "示例:\n"
            "  tracker warm                         # 预热一次 (持仓+自选)\n"
            "  tracker warm --symbols AAPL TSLA     # 额外代码也预热\n"
            "  tracker warm --interval 300          # 常驻 (全机唯一; 已有时等待接管)\n"
            "  tracker warm --calendar-only --json  # 只预热日历, JSON 输出\n"
        ),
    )
    mode = p_w.add_mutually_exclusive_group()
    mode.add_argument(
        "--once", action="store_true", help="只预热一次 (默认行为)"
    )
    mode.add_argument(
        "--interval",
        type=positive_int,
        default=None,
        metavar="SECONDS",
        help="常驻保温间隔秒数 (启动先预热一次, 之后按间隔重复)",
    )
    scope = p_w.add_mutually_exclusive_group()
    scope.add_argument(
        "--quotes-only", action="store_true", help="只预热行情 + 汇率"
    )
    scope.add_argument(
        "--calendar-only", action="store_true", help="只预热财经日历"
    )
    p_w.add_argument(
        "--symbols",
        nargs="+",
        default=None,
        metavar="SYMBOL",
        help="额外预热代码 (可多个; 默认只覆盖持仓 + 自选)",
    )
    _add_refresh_arg(p_w, "忽略行情 5min 磁盘缓存强制刷新")
    _add_json_arg(p_w, "输出 JSON")
    p_w.set_defaults(func=_cmd(".warm", "cmd_warm"))


def _add_doctor_parser(sub: argparse.ArgumentParser) -> None:
    # ---- doctor (数据源健康 / 缓存覆盖 / 完整性体检) ----
    p_doc = _subparser(sub, 
        "doctor",
        help="数据健康体检 (数据源成功率 / 缓存覆盖 / 本地完整性)",
        epilog=(
            "默认只读本地, 零网络。回答「页面上的数来自哪里、谁在失败、组合里\n"
            "谁缺数据」; 总体异常 (down) 时退出码为 1, 可接告警脚本。\n"
            "示例:\n"
            "  tracker doctor                       # 近 24h 健康度 + 缓存覆盖\n"
            "  tracker doctor --window 72           # 看近 3 天\n"
            "  tracker doctor --json                # 机器可读 (含全部来源明细)\n"
            "  tracker doctor --probe               # 主动打一次真实行情/汇率\n"
            "  tracker doctor --probe --symbols AAPL 0700.HK\n"
            "  tracker doctor --clear-events        # 清空历史健康事件\n"
        ),
    )
    p_doc.add_argument(
        "--window",
        type=int,
        default=24,
        metavar="HOURS",
        help="统计窗口小时数 (默认 24)",
    )
    p_doc.add_argument(
        "--probe",
        action="store_true",
        help="主动联网探测 (慢): 全球/A股/港股/加密行情 + USD/CNY 汇率",
    )
    p_doc.add_argument(
        "--symbols",
        nargs="+",
        default=None,
        dest="probe_symbols",
        metavar="SYMBOL",
        help="--probe 的自定义代码 (可多个)",
    )
    p_doc.add_argument(
        "--clear-events",
        action="store_true",
        help="清空健康事件记录 (排障后重置)",
    )
    _add_json_arg(p_doc, "输出 JSON")
    p_doc.set_defaults(func=_cmd(".doctor", "cmd_doctor"))


def _add_webdav_parser(sub: argparse.ArgumentParser) -> None:
    # ---- webdav (远端 portfolio/watchlist 同步) ----
    p_wd = _subparser(sub, 
        "webdav",
        help="WebDAV 远端持仓/自选同步 (status / pull / push)",
        epilog=(
            "配置: 数据目录 webdav.json (或 env TRACKER_WEBDAV_CONFIG 指定路径),\n"
            "密码优先取 env TRACKER_WEBDAV_PASSWORD (配置 password_env 可改名)。\n"
            "启用后读取/保存 portfolio.json、watchlist.json 会自动与远端同步;\n"
            "本地文件作为缓存保留, 离线时仍可打开。\n"
            "示例:\n"
            "  tracker webdav status                # 查看配置 / 上次同步 / 冲突\n"
            "  tracker webdav status --check        # 同时联网检查远端元信息\n"
            "  tracker webdav pull                  # 拉取全部接管文件\n"
            "  tracker webdav pull portfolio --force   # 用远端覆盖本地 (本地先存档)\n"
            "  tracker webdav push watchlist --force   # 用本地覆盖远端\n"
        ),
    )
    wd_sub = p_wd.add_subparsers(dest="webdav_action", required=True)

    wd_status = _subparser(wd_sub, "status", help="查看同步状态")
    wd_status.add_argument(
        "--check", action="store_true", help="联网检查远端文件 (HEAD, 失败回退 GET)"
    )
    wd_status.add_argument("--config", default=None, help="webdav.json 路径")
    _add_json_arg(wd_status, "输出 JSON")
    wd_status.set_defaults(func=_cmd(".webdav", "cmd_webdav"))

    for action, help_text in (
        ("pull", "从远端拉取到本地缓存"),
        ("push", "把本地缓存推送到远端"),
    ):
        p = _subparser(wd_sub, action, help=help_text)
        p.add_argument(
            "target",
            nargs="?",
            default="all",
            choices=["all", "portfolio", "watchlist", "portfolio.json", "watchlist.json"],
            help="目标文件 (默认 all = 配置里接管的全部文件)",
        )
        p.add_argument(
            "--force",
            action="store_true",
            help="pull: 远端覆盖本地 (本地版本先存档); push: 本地覆盖远端",
        )
        p.add_argument("--config", default=None, help="webdav.json 路径")
        _add_json_arg(p, "输出 JSON")
        p.set_defaults(func=_cmd(".webdav", "cmd_webdav"))


def _add_init_parser(sub: argparse.ArgumentParser) -> None:
    # ---- init (首次使用: 模板落地到数据目录) ----
    p_init = _subparser(sub, 
        "init",
        help="把包内配置模板复制到数据目录 (首次使用)",
        epilog=(
            "示例:\n"
            "  tracker init            # 生成缺失的 portfolio/watchlist/settings/ibkr/longport/eodhd/wallet_history/webdav.json\n"
            "  tracker init --force    # 用模板覆盖已存在的配置\n"
            "数据目录: $TRACKER_HOME > 源码树仓库根 > 平台用户目录 (Linux ~/.local/share/tracker 等)\n"
        ),
    )
    p_init.add_argument(
        "--force", action="store_true", help="用模板覆盖已存在的配置文件"
    )
    _add_json_arg(p_init, "输出 JSON")
    p_init.set_defaults(func=_cmd(".init", "cmd_init"))


_SUBCOMMAND_REGISTRARS = (
    _add_snapshot_parser,
    _add_nav_parser,
    _add_wallet_nav_parser,
    _add_quote_parser,
    _add_fundamentals_parser,
    _add_watchlist_parser,
    _add_portfolio_parser,
    _add_report_parser,
    _add_export_parser,
    _add_fx_parser,
    _add_history_parser,
    _add_kline_parser,
    _add_calendar_parser,
    _add_search_parser,
    _add_compare_parser,
    _add_index_kline_parser,
    _add_import_parser,
    _add_sync_parser,
    _add_longport_login_parser,
    _add_eodhd_parser,
    _add_import_wallet_parser,
    _add_cache_parser,
    _add_warm_parser,
    _add_doctor_parser,
    _add_webdav_parser,
    _add_init_parser,
)


def build_parser() -> argparse.ArgumentParser:
    """构建顶层 argparse 解析器, 注册全部子命令."""
    # 默认路径在 build_parser() 调用时解析: 测试/调用方 monkeypatch
    # tracker.cli.DEFAULT_PORTFOLIO / DEFAULT_WATCHLIST 后, 注册函数读到同一份值。
    from . import DEFAULT_PORTFOLIO as _portfolio, DEFAULT_WATCHLIST as _watchlist

    globals()["DEFAULT_PORTFOLIO"] = _portfolio
    globals()["DEFAULT_WATCHLIST"] = _watchlist

    ap = argparse.ArgumentParser(
        prog="tracker",
        description="Madeleine Portfolio Tracker 命令行工具 (持仓 / 自选 / 行情 / 汇率 / 缓存)",
        epilog=(
            "示例:\n"
            "  python -m tracker.cli snapshot --json\n"
            "  python -m tracker.cli quote AAPL 600519.SS\n"
            "  python -m tracker.cli fundamentals AAPL --json\n"
            "  python -m tracker.cli watchlist add AAPL --upper1 250\n"
            "  python -m tracker.cli portfolio add AAPL --quantity 10 --avg-cost 180\n"
            "  python -m tracker.cli export -f md -o snapshot.md\n"
            "  python -m tracker.cli report -f csv -o report.csv\n"
        ),
    )
    ap.add_argument("-v", "--version", action="version", version=f"tracker {VERSION}")
    sub = ap.add_subparsers(dest="command", metavar="<子命令>", required=True)
    for register in _SUBCOMMAND_REGISTRARS:
        register(sub)
    return ap
