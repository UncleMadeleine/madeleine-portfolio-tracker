---
name: portfolio-tracker
description: Use when the user asks to check or manage their investment portfolio, holdings, watchlist, stock prices, price-threshold alerts, exchange rates, historical NAV, wallet NAV, on-chain wallet history, fundamentals / valuation (PE, PB, dividend yield, filings), IBKR sync, LongBridge/Longport (长桥) quotes/positions/login, EODHD (BYOK) status/config, data-source health / data doctor, online provider contracts, or quote cache in this repo (madeleine-portfolio-tracker). Trigger keywords: 持仓, 组合, 自选, watchlist, 股票, 行情, 报价, quote, 基本面, fundamentals, 估值, PE, PB, 股息率, 财报, filings, 汇率, fx, IBKR, 长桥, longport, longbridge, EODHD, BYOK, 快照, snapshot, 净值, nav, 历史净值, 钱包净值, wallet-nav, 链上钱包, 钱包历史, 缓存, 缓存保温, 预热, warm, 数据健康, doctor, 成功率, 契约测试, K线, kline, 指数, index, 导入, import, 搜索, search, 对比, compare. Operate it through the CLI `python -m tracker.cli <子命令>` (alias `python -m tracker`). Also covers editing portfolio.json / watchlist.json / ibkr.json / longport.json / eodhd.json / wallet_history.json and the Yahoo symbol conventions.
---

# Madeleine Portfolio Tracker CLI

本地多市场投资组合追踪 (A股/B股/北交所/港股/美股/德股/荷兰股/英股/加股/澳股/日股/韩股/新加坡股/巴西股 + 加密货币 + 宏观/风险指数)。
数据层抽象为 **provider 层** (`tracker/providers/`): 四个市场域各一个 provider —
全球股票 (美股/港股/欧股/日韩等, IBKR→长桥→yfinance→港股 akshare→港股新浪兜底)、A股/B股 (.SS/.SZ/.BJ, 长桥可选前置→akshare 固定优先→新浪→yfinance)、
加密货币 (`BASE-QUOTE` 连字符代码, Binance 优先→Gate.io→Hyperliquid(仅USD系)→yfinance; 数据源偏好 settings.json `crypto_source` 或 CLI `--crypto-source`, 默认 auto=默认链, 指定源前置失败自动回落),
指数 (`IX.<KEY>`, 中国指数 akshare 优先, 其余 yfinance→akshare 新浪兜底; 水泥网/商品期货/恒生官网/Cameco 铀价/FRED 国债与信用利差指数为专属源无兜底)。
各域只在投资组合/watchlist 聚合, 数据层面严格分域。有 Streamlit 页面
(`python -m streamlit run tracker/ui/app.py`, 9 页: 组合 `/` · K线 `/kline` · 指数K线 `/index` · 基本面 `/fundamentals` · 日历 `/calendar` · 钱包净值 `/wallet` · 导入 `/import` · 数据健康 `/health` · 设置 `/settings`)
和命令行两套入口。**AI 操作请优先用 CLI。**

所有子命令都支持机器可读输出: 多数是 `--json`; `report`/`export` 用 `-f json`
(report 默认 md, export 默认 json)。无表格花哨格式, 便于解析。

## 运行入口

```bash
# 源码树 (仓库根目录)
cd ~/Project/madeleine-portfolio-tracker
.venv/bin/python -m tracker.cli <子命令> [选项]     # 统一入口
.venv/bin/python -m tracker <子命令>               # 等价别名

# pip 安装后 (pip install madeleine-tracker / pipx): 直接有 tracker 命令,
# 数据落平台用户目录 (见「配置文件」一节), 无需进入仓库目录
tracker <子命令> [选项]
tracker init        # 首次使用: 生成配置模板 (数据目录下)
tracker-ui          # pip 安装后起 Streamlit 页面 (等价 streamlit run tracker/ui/app.py)
```

## 子命令速览

| 子命令 | 作用 | 常用示例 |
|---|---|---|
| `snapshot` | 持仓+自选快照(含阈值提醒) | `snapshot --json`, `snapshot --base USD`, `snapshot --watchlist 科技`, `snapshot --yield` (自选附带 TTM 股息率列), `snapshot --save` (同时落历史净值) |
| `nav` | 历史净值 (读取/保存/回填) | `nav`, `nav --days 30 --json`, `nav --save`, `nav --backfill --days 365`, `nav --backfill --dry-run` |
| `wallet-nav` | 钱包历史净值 (链上转账回放) | `wallet-nav eth 0x... --days 90`, `wallet-nav tron T... --base CNY --json`, `wallet-nav solana H... --max-assets 20` |
| `quote` | 实时行情 | `quote AAPL 600519.SS`, `quote AAPL --refresh` (跳过 5min 磁盘/负缓存) |
| `fundamentals` | 基本面: 估值快照 / 历史 PE·PB / 最新财报链接 | `fundamentals 601398.SS`, `fundamentals AAPL --filings --json`, `fundamentals 0700.HK --history pe --months 60` |
| `watchlist` | 自选管理 list/add/remove/triggered/import-longport | `watchlist list`, `watchlist list --yield` (附带 TTM 股息率列), `watchlist triggered` (只输出到达阈值的自选), `watchlist triggered --json`, `watchlist add TSLA --list 科技 --upper1 420`, `watchlist add 601398.SS --metric dividend_yield --lower1 4`, `watchlist import-longport --dry-run` (长桥自选导入, 分组→列表, 代码归一) |
| `portfolio` | 持仓管理 list/add/remove/set-base | `portfolio list`, `portfolio add AAPL --quantity 10 --avg-cost 180`, `portfolio set-base USD` |
| `fx` | 汇率 | `fx USD CNY` |
| `history` | 历史价格 | `history AAPL --months 12` |
| `kline` | K线蜡烛图 (HTML/PNG+摘要); `--ratio 分母` 出比值K线 | `kline AAPL --months 6 --ma 5,20,60`, `kline 0700.HK --period weekly --open`, `kline AAPL --png` / `-o chart.png` 导出 PNG, `kline 0700.HK --ratio NPN.JO --ratio-fx` (腾讯÷南非报业, 跨币种按历史汇率), `--json` 出数据, `--refresh` 强刷 |
| `calendar` | 财报/重大事件日历 (持仓+自选) | `calendar`, `calendar --months 3 --json`, `calendar --watchlist 科技`, `--longport` 开长桥兜底, `--refresh` 强刷 |
| `search` | 代码/名称搜索→规范代码 | `search 腾讯 --json`, `search 700 --limit 5`, `search AAPL --exact` |
| `compare` | 多股走势对比 (归一化) | `compare AAPL 0700.HK 600519.SS`, `compare AAPL NVDA --json`, `--raw` 不归一化 (原币种), `--ratio 分子 分母` 额外画比例线 (默认原币比值, `--ratio-fx` 历史汇率调整), `--metric mcap` 市值对比 (统一折算 `--currency`, 缺省组合基础货币), `--png` 导出 PNG, `--refresh` 强制刷新 (含比例线汇率缓存) |
| `index-kline` | 宏观/风险指数K线 (IX.<KEY>) | `index-kline IX.DXY --months 12`, `index-kline IX.DXY --png`, `index-kline IX.CSI300 --list` (指数默认无成交量副图, `--volume` 才显示) |
| `import` | 统一持仓导入 (ibkr/longport/wallet/file) | `import ibkr --dry-run`, `import longport --dry-run`, `import wallet eth 0x... --dry-run`, `import file 持仓.csv --dry-run` |
| `longport-login` | 长桥 OAuth 登录 (浏览器授权) | `longport-login` (token 由 SDK 缓存于 ~/.longbridge/openapi/tokens/<client_id>, 旧 SDK 为 ~/.longport/..., 自动刷新), `longport-login --json` 只出授权 URL (供脚本), `-o <文件>` 写 URL 到文件 |
| `eodhd` | EODHD BYOK 状态/连通性自检 | `eodhd status`, `eodhd status --json`, `eodhd test AAPL 0700.HK --json` (token 未配置时 status 说明原因, test 退出码 2) |
| `webdav` | WebDAV 远端持仓/自选同步 | `webdav status`, `webdav status --check --json`, `webdav pull portfolio --force`, `webdav push watchlist --force` |
| `report` | 自选监控阈值报告 | `report -f json -o report.json`, `report -f csv -w 科技` |
| `export` | 组合快照导出 | `export -f md -o snapshot.md`, `export -f json` |
| `sync` | IBKR 同步 (兼容入口→import ibkr; 缺省追加合并, 与 import 一致, `--overwrite` 才覆盖) | `sync --dry-run` |
| `import-wallet` | 链上钱包导入 (兼容入口→import wallet; 缺省只查询, `--add`/`--overwrite` 才写盘) | `import-wallet eth 0x... --add` |
| `cache` | 行情磁盘缓存 | `cache info`, `cache clear`, `cache prune [--dry-run]` (孤儿), `cache gc [--dry-run]` (旧源签名/损坏/过期) |
| `warm` | 主动预热/保温行情、汇率、日历、持仓K线与估值快照 (不依赖前端进程) | `warm`, `warm --symbols AAPL TSLA`, `warm --calendar-only --json`, `warm --interval 300` (常驻) |
| `doctor` | 数据健康体检 (来源成功率/耗时/最近失败 + 持仓自选行情/K线/汇率/基本面缓存缺口 + 本地完整性) | `doctor`, `doctor --window 72`, `doctor --json`, `doctor --probe` (主动联网), `doctor --clear-events`; 总体异常退出码 1 |
| `init` | 首次使用: 模板落地到数据目录 | `init`, `init --force` |

`--help` 查看每个子命令的完整参数: `python -m tracker.cli snapshot --help`; `-v/--version` 看版本。
`kline` / `compare` 接受宽松输入 (中文名/裸数字/非规范代码), 自动搜索回退到规范代码。
`-w`/`--list` (report/export/watchlist) 支持逗号分隔多列表 (取并集)。
取数子命令 (snapshot/nav/quote/history/kline/compare/watchlist/report/export) 均有数据源开关
`--akshare` / `--ibkr` / `--longport` / `--crypto-source`, 语义一致 (指定源前置, 失败回落默认链)。

## 代码规范 (自有后缀规范 + 内部 type 字段)

后缀规范是**本项目自定义的** (恰好与 Yahoo Finance 兼容), provider 按它适配我们的代码;
域的**权威判据是内部 `type` 字段** (`global`/`cn`/`crypto`, 指数域为 `index`), 由系统在所有写入路径
(portfolio/watchlist 保存、IBKR/A股/钱包导入、搜索结果) 自动推导和覆写 —— 用户不可见、不可改,
手改 JSON 里的 type 会在下次保存时被纠正。路由按 `type` 走, 不在取数时重复猜后缀。

| 市场 | 后缀 | 示例 | 币种 | type | 说明 |
|---|---|---|---|---|---|
| 美股 | 无 | `AAPL` | USD | global | 含类别股 `BRK-B` / 优先股 `WFC-PL` |
| A股 | `.SS`/`.SZ` | `600519.SS` `000001.SZ` | CNY | cn | `.SH` 别名自动归一为 `.SS` |
| B股 | `.SS`/`.SZ` | `900902.SS` `200012.SZ` | USD / HKD | cn | 沪 B 美元 / 深 B 港币 |
| 北交所 | `.BJ` | `830799.BJ` | CNY | cn | |
| 港股 | `.HK` | `0700.HK` (4位补零) | HKD / CNY / USD | global | 多柜台: 人民币柜台 `8` 开头 5 位码以 CNY 计价 (如 `82318.HK` 中国平安-R); 美元柜台只属于 ETF 三柜台, 代码 `09xxx`/`41xxx` (如 `9804.HK` PP越南-U / `09070.HK` 平安香港高息-U / `09188.HK` 华夏沪深三百-U) 以 USD 计价。美元柜台币种由数据源自报, 不能按代码形态推导 (`normalize` 剥前导零后 `9070.HK` 与 `9988.HK` 阿里同形) |
| 德股 | `.DE` 等 | `SAP.DE` | EUR | global | `.F`/`.BE`/`.DU`/`.HM`/`.MU` |
| 荷兰股 | `.AS` | `PRX.AS` | EUR | global | Euronext 阿姆斯特丹 (XAMS), 如 `PRX.AS` Prosus / `ASML.AS` 阿斯麦; IBKR 交易所代号 `AEB` |
| 英股 | `.L` | `BP.L` | GBP | global | Yahoo 报价为便士, 系统自动 ÷100; `.IL`=LSE 国际挂盘 (IOB, 如 `KAP.IL` Kazatomprom GDR, **USD 计价**), `.AL` 同属伦交所 |
| 加股 | `.TO` 等 | `RY.TO` | CAD | global | `.V`/`.CN`/`.NE` |
| 澳股 | `.AX` | `BHP.AX` | AUD | global | |
| 日股 | `.T` | `9984.T` `6758.T` | JPY | global | 东京证券交易所 (JPX); `.JP` 别名自动归一为 `.T`; 代码为 4 位数字, 不补零 |
| 韩股 | `.KS`/`.KQ` | `005930.KS` `005935.KS` `035720.KQ` | KRW | global | KRX: `.KS`=KOSPI 主板, `.KQ`=KOSDAQ; 6 位代码保留前导零; 普通股/优先股为并列代码 (三星电子 `005930.KS` / 优先股 `005935.KS`); `.KR` 不作为别名 (两板同族无法判归哪板) |
| 新加坡股 | `.SI` | `D05.SI` | SGD / USD | global | `.SG` 别名自动归一为 `.SI` (yfinance 无 `.SG` 数据); SGX 有 SGD 与 USD 计价证券 |
| 巴西股 | `.SA` | `PETR4.SA` | BRL | global | B3; IBKR 交易所代号 `B3` (旧 `BVMF` 已下线) |
| 加密货币 | `-QUOTE` | `BTC-USD` `ETH-USDT` | 计价货币 | crypto | 无分隔符 `BTCUSD` 自动补全; 稳定币计价按 USD 等价估值 |
| 指数 | `IX.<KEY>` | `IX.DXY` `IX.VIX` `IX.CEMPI` `IX.LC` `IX.XAU` `IX.WTI` `IX.GOLDSILVER` `IX.GOLDOIL` `IX.US10Y2Y` `IX.HY_OAS` `IX.IG_OAS` `IX.URANIUM` `IX.HSAHP` | 各异 | index | 已收录 64 个, `index-kline --list` 可查 |

- 推导唯一入口: `symbols.type_for_symbol()`; 单字母连字符是美股类别股 (`BRK-B` → global),
  `P+系列字母` 连字符 (`WFC-PL`) 是美股优先股, 都不是 crypto。
- 加密货币无分隔符写法 (`BTCUSD`/`ETHUSDT`/`BTCFDUSD`) 保存时自动补全为 `BASE-QUOTE`。
- **稳定币计价 = USD 等价估值**: `BTC-USDT`/`BTC-USDC`/`BTC-FDUSD` 等代码形态保留 (数据源交易对),
  但估值币种归一为 USD (`symbols.valuation_currency`, parse/行情源/汇率链共用的单一权威点)。
  汇率链 (CFETS + Yahoo 法币对) 没有 `USDT→X` 通道, 不归一会让持仓/自选整行拿不到汇率被
  排除出视图 (总市值/权重/盈亏少算); 代价是脱锚时 (历史 ~3% 级) 有同幅误差, 精确口径请持有
  `BTC-USD`。钱包导入 `--base-currency USDT/USDC` 同样归一为 USD (避免 `USDT-USDT` 自配对)。
  币本位计价 (`ETH-BTC` 等) 不折算, 视图给「币本位计价, 无法按 USD 等价估值」的明确原因。
- B股: 沪 B (900xxx.SS) 以**美元**交易, 深 B (200xxx.SZ) 以**港币**交易, `avg_cost` 按实际交易币种。
- 英股 `.L`/`.AL` (LSE 主板/AIM): IBKR 与 Yahoo 均以**便士**报价, 行情与 IBKR 导入的 `avg_cost` 都由系统 ÷100 折成英镑; `.IL` (IOB) 币种由数据源自报 (KAP.IL=USD), 不折算。
- 测试用例、搜索结果、IBKR 导入 (`ibkr_to_yahoo`) 产出的代码均符合本规范。
- 无法识别的后缀报 `无法识别的交易所后缀`; 非法连字符代码报 `无法识别的代码`。

### 数据源优先级 (provider 层)

| type | 实时行情 | 历史K线 |
| global | IBKR(可选, 优先)→ 长桥(可选)→ EODHD(可选, quotes=primary)→ yfinance 批量 → 港股 akshare → EODHD(可选, quotes=fallback) → 港股新浪 | IBKR(可选)→ 长桥(可选)→ EODHD(可选, priority=primary)→ yfinance (港股可 `--akshare` 翻转) → EODHD(可选, fallback) |
| cn | **akshare 优先** → 新浪 → yfinance (长桥可选前置, 沪深代码 .SH/.SZ) | **akshare 优先** → yfinance (长桥可选前置) |
| crypto | **Binance API** → Gate.io 现货 → Hyperliquid 永续(仅USD系) → yfinance (偏好 `crypto_source`/`--crypto-source`) | **Binance klines** → Gate.io → Hyperliquid → yfinance |
| index | — (指数无实时行情, 不参与持仓聚合) | 中国指数 **akshare 优先** → yfinance; 美股 SPX/NDX/DJI 有新浪兜底; 水泥网 (CEMPI 等) / 商品期货主力连续 (`IX.AU` 黄金 `IX.AG` 白银 `IX.JD` 鸡蛋 `IX.M` 豆粕 `IX.A` 豆一 `IX.B` 豆二 `IX.LH` 生猪 `IX.LC` 碳酸锂) / Cameco 铀价 (`IX.URANIUM` 现货 `IX.URANIUM_LT` 长协, 月K) / FRED 国债与信用利差 (`IX.US2Y` / `IX.US10Y2Y` / `IX.US10Y3M` / `IX.IG_OAS`·`IX.BBB_OAS`·`IX.HY_OAS`·`IX.CCC_OAS`) / 恒生官网 (IX.HSAHP) 为专属源无兜底 |

逐代码源链可在设置页「数据源 → 回退顺序」按 provider / 行情 / 历史拖动编辑
（自动保存到 `settings.json` 的 `source_order`，也支持 ↑/↓ 与 Alt/Ctrl+↑/↓）。
列表从上到下即优先级，手写配置里未列出的源自动补到末尾；空 `{}` = 沿用上表默认链。
IBKR / 长桥也在列表里参与排序；`use_ibkr` / `use_longport` 开关只控制是否启用，
位置决定优先级（排在前面先命中，排在 yfinance 后面只为 leftovers 兜底）。
TTM 股息率不单独配置：直接复用 quote 链顺序，只保留能提供股息率的源
（默认 global: ibkr→longport→yfinance→eodhd；cn: longport→yfinance，但以用户 quote 顺序为准）；
东财/新浪无股息率，自动跳过。

**A股/港股实时行情 (akshare 源) 的实现细节**: 走东财 push2 `stock/get` **单代码**接口
(secid 市场段: `.SS`=1 / `.SZ`/`.BJ`=0 / `.HK`=116+5位码), 一个请求拿齐
最新价/昨收/涨跌幅/名称/总市值/市净率, 实测 0.4-0.8s。不用 akshare 的全市场
spot (`stock_zh_a_spot_em`/`stock_hk_spot_em`): 那兩個内部分页拉全市场 (A股 ~5926 只
= 60 页, 页间 sleep), 单次 42-102s, 任何秒级超时都必然失败 —— 改之前 "A股 akshare
优先 / 港股 akshare 兜底" 实际从未生效, 只是每次白等再落 yfinance。单代码接口还比
全市场表多给**港股的总市值/市净率** (全市场 spot 的最终列把这两个丢了), 港股的
PB/市值阈值提醒因此有了东财实时口径。单代码行情带 5s 进程内缓存 + per-key 单飞 +
失败 15s 占位 (东财不可达时不反复打)。历史K线仍走 akshare 的 `stock_zh_a_hist` /
`stock_hk_hist` (本身是 per-symbol)。

**东财 push2 整段不可达时**: A股/港股行情自动回落 `akshare_sina` 源 (新浪
`hq.sinajs.cn` 单代码, 沪深+港股; 北交所新浪返回全 0 占位, 不参与)。健康记录
会带出真实原因 (`ConnectionError: RemoteDisconnected` / 超时 / `data=null`),
不再统一显示「akshare 行情不可用」。Yahoo 实时行情走 v7
`finance/quote` 批量接口 (100 个代码/请求, 复用 yfinance 的 session/crumb;
不再逐代码 `Ticker.get_info()`), 连续空批/超时后进入 180s 熔断, 冷却期跳过
yfinance 逐代码回源 (避免 600+ 只代码各超时一次把限流窗口越撞越长)。

代码搜索 (`tracker/search.py`) 为**纯在线分域接口**:
- A股/北交所: 东财 suggest (支持中文名/拼音)
- 美股/港股: IBKR 合约匹配 (Gateway 在线时) → 东财 suggest (纯数字补零/中文查询, 只收港股行,
  故 `search 腾讯`/`search 700` 可命中 0700.HK) → yfinance Search → 合法代码直查
- crypto: yfinance Search

无本地目录、无缓存快照; 接口失败即该域空结果, 由各域合法代码直查兜底。
美股/港股/crypto 搜中文名基本无结果 (东财 suggest 源在全球域只认领港股行)。

## 配置文件

数据目录 = 环境变量 `TRACKER_HOME` > 源码树仓库根 > 平台用户目录
(Linux `~/.local/share/tracker` / macOS `~/Library/Application Support/tracker` /
Windows `%APPDATA%\tracker`)。源码树里跑就是仓库根 (与旧版一致); pip 安装
(`pip install madeleine-tracker`) 后数据落平台目录, 不写进 site-packages。
运行产物 (行情缓存 quotes_cache.db / K线 HTML / 长桥登录状态) 在数据目录的
`var/` 子目录。历史净值单独存 `<数据目录>/nav_history.db` (`TRACKER_NAV_DB` 可覆盖),
与行情缓存分离: `cache clear` 不会清掉净值历史。首次使用 `tracker init` 把包内模板 `tracker/templates/*.example.json`
复制成数据目录下的真实配置 (已存在则跳过, `--force` 覆盖)。

常用环境变量: `TRACKER_CACHE_DB` (覆盖共享行情缓存 SQLite 路径, 须绝对路径; 默认 `var/quotes_cache.db`) ·
`TRACKER_TIMEOUT_THREADS` (阻塞型调用超时线程上限, 默认 64) ·
`TRACKER_SOLANA_RPC` (Solana 自定义 RPC 节点, 逗号分隔) ·
`TRACKER_HEALTH_DISABLE=1` (关闭健康事件落盘) · `IBKR_CONFIG` / `IBKR_MODE` ·
`LONGPORT_CONFIG` · `EODHD_CONFIG` / `TRACKER_EODHD_TOKEN` / `EODHD_API_TOKEN` ·
`TRACKER_WALLET_HISTORY_CONFIG` / `TRACKER_EXPLORER_KEY` ·
`TRACKER_WEBDAV_CONFIG` / `TRACKER_WEBDAV_PASSWORD`。

- `portfolio.json`: `{"base_currency": "CNY", "holdings": [{"symbol", "type", "quantity", "avg_cost"}]}`
  `type` 为系统维护的内部域标记, 保存时自动按 `symbols.type_for_symbol()` 推导/覆写。
  `base_currency` 大小写不敏感, 读取/保存时归一为大写 (如 `usd`→`USD`); 非法/空值回退 `CNY`。
  均为用户本地数据 (已 gitignore), 模板随包分发在 `tracker/templates/portfolio.example.json`。
- `webdav.json`: WebDAV 远端同步配置 (默认 `enabled=false`)。启用后
  portfolio.json / watchlist.json 以远端目录为准, 本地只作缓存; 读取前按
  `poll_interval` 条件拉取, 保存后自动推送。密码可用 env
  `TRACKER_WEBDAV_PASSWORD`; 冲突默认保留本地并把远端版本存到
  `var/webdav-conflicts/`。详见 README「WebDAV 远端持仓 / 自选同步」。
- `watchlist.json`: 扁平条目列表, 一个代码可属多个列表, 支持两级阈值与指标基准:
  ```json
  {"watchlist": [
    {"symbol": "TSLA", "lists": ["科技", "美股"], "upper_1": 420, "upper_2": 450,
     "lower_1": 280, "lower_2": 250, "note": "两级提醒", "type": "global"},
    {"symbol": "600036.SS", "lists": ["银行"], "metric": "pb", "upper_1": 1.2, "lower_1": 0.8},
    {"symbol": "AAPL", "lists": ["美股"], "metric": "mcap", "upper_1": 4000000000000, "note": "市值提醒"},
    {"symbol": "601398.SS", "lists": ["银行"], "metric": "dividend_yield", "lower_1": 4, "note": "TTM 股息率跌破 4%"}
  ]}
  ```
  `metric` 支持 `price`(默认) / `pb` / `mcap` / `dividend_yield`; TTM 股息率阈值按百分数
  (4 = 4%)。整张表要看 TTM 股息率列时用 `watchlist list --yield` 或 `snapshot --yield`
  (批量取 Yahoo trailingAnnualDividendYield; A股/港股 yfinance 失败回落东财快照时,
  东财没有股息率 → 自动滑到长桥 DividendRatioTtm, 全球股票再试 IBKR generic tick 456,
  最后兜底 EODHD; 6h 缓存)。
  `metric` 阈值基准: `price`=现价 (默认, 阈值按当地货币) /
  `pb`=市净率 (阈值按 PB 倍数, 每股净资产来源: 条目手写 `pb` 键 > 行情自带
  长桥/akshare > Yahoo fundamentals, 缓存 6h) / `mcap`=总市值 (阈值按当地货币
  绝对金额, 来源同优先级: 条目手写 `mcap` 键 > 行情自带 > fundamentals)。
  省略 `metric` 时: 条目含手写 `pb` 键 → 基准推断为 pb; 含手写 `mcap` 键 → 推断为
  mcap; 否则 price (手写键既是数据覆盖值, 也会在缺省 metric 时暗示基准; 想保留
  覆盖键又用 price 基准需显式写 `metric: "price"`; 页面「指标基准」留空会钉为 price)。
  指标缺失 (crypto/无数据源) → 「指标无数据」, 不判区间内、不误报触发。
  可选 `name` 显示名: 日历页在数据源无名称时用它补全; 页面保存自选会保留编辑器
  未展示的字段 (含 `name` 与自定义键)。
  `type` 由系统自动维护 (读取/保存时均会补写覆写), 手改无效。
- `settings.json`: 页面显示与数据源偏好 (已 gitignore, 模板 `tracker/templates/settings.example.json`):
  `color_scheme` (cn 红涨绿跌 / intl 绿涨红跌, 默认 cn) ·
  `use_ibkr` (默认 false) · `use_ibkr_fx` (默认 false, IBKR 外汇行情需单独订阅 IDEALPRO) ·
  `use_longport` (默认 false) ·
  `source_order`: 各 provider 的回退顺序（含 IBKR / 长桥），例如
  `{"global": {"quote": ["longport", "akshare_em", "yfinance", "eodhd"]}}`；
  TTM 股息率复用 quote 链顺序，不需要单独配置；
  未配置/空对象 = 默认链，未列出的源自动补到末尾。设置页可直接拖动排序并自动保存。
  旧 `prefer_akshare` / `crypto_source` 仍兼容，作为未配置 `source_order` 时的快捷偏好。
  设置页切换数据源即时生效 (连进程内负缓存一起清); 直接改文件则重启 streamlit 生效。
- `ibkr.json`: IBKR 连接参数 + 交易所映射 (数据目录下)。**从配置文件读取, 不写死在代码里**：
  - 模板随包分发 `tracker/templates/ibkr.example.json`; `tracker init` 可生成数据目录下的
    真实配置 `ibkr.json` (可含敏感信息, 不会误提交; 源码树里该文件已 gitignore)
  - 优先级: 显式 path > env `IBKR_CONFIG=/path` > 数据目录 `ibkr.json` > 包内模板兜底
  - 缺字段自动继承模板/兜底值; 所有下划线开头的键 (`_comment`/`_说明`) 被忽略
  - Gateway 端口由 `mode` 决定 (paper=4002 / live=4001), 显式 `"port"` 优先, env `IBKR_MODE` 可临时覆盖
  - `exchanges` 键名与 `contract_spec` 读取的一致: US/HK/CN_SH/CN_STAR/CN_SZ/BJ/DE/NL/GB/GB_IOB
    (LSE 国际挂盘, 默认 `LSEIOB1`, 对应 `.IL` 后缀)/
    CA/CA_V (默认 `VENTURE`)/CA_CN/CA_NE/AU/JP/KR/KR_KQ/SG/BR;
  - `skip_exchanges`: 未订阅行情的交易所代号列表 (如 `["TSE","VENTURE","LSEIOB1","IBIS"]`),
    命中的代码跳过 IBKR 行情/K线/股息率, 直接走后续源;
    删除某个键即用内置默认路由
  - **开发 IBKR 相关功能前必读 `docs/ibkr-readonly-api.md`**: 本项目只用只读 API
    (行情/K线/汇率/持仓), 禁写 API (下单/撤单/订单信息查询, 只读模式下不可得)
- `longport.json`: 长桥 (LongPort) OpenAPI 接入 (`pip install longbridge` 优先, 旧 `longport` 自动回退; env `LONGPORT_CONFIG` 可指定其他路径):
  - 模板随包分发 `tracker/templates/longport.example.json`; `tracker init` 生成数据目录下的真实配置
  - `auth: oauth` (推荐): 填入 OAuth 客户端注册返回的 `client_id` (注册命令见模板),
    然后 `tracker longport-login` 或 UI 导入页「长桥账户」标签登录; token 由 SDK
    缓存于 ~/.longbridge/openapi/tokens/<client_id> 并自动刷新 (新 longbridge SDK,
    与 longbridge CLI 共享); 旧 longport SDK 使用 ~/.longport/openapi/tokens/<client_id>,
    两套 token 不互通 (切换 SDK 后需重新登录)
  - `auth: apikey`: 开发者中心 User Center 的 app_key/app_secret/access_token (90 天过期)
  - UI 登录引导在独立子进程运行 (SDK OAuth build 会冻结嵌入它的解释器), 状态文件
    <数据目录>/var/longport_oauth_state.json, 事件流: starting → waiting(含授权 URL) → ok/error
  - 长桥代码映射: 内部 0700.HK ↔ 700.HK, 600519.SS ↔ 600519.SH, AAPL ↔ AAPL.US,
    D05.SI ↔ D05.SG, 000001.SZ 等深市代码原样支持, 类别股/优先股 TAP-A ↔ TAP.A.US /
    WFC-PL ↔ WFC.PR.L.US; 德英加澳日韩/北交所不支持 (行情前置自动跳过, 回落默认源)
  - 长桥账户里的退市/改码旧代码 (ERJ→EMBJ、BRFS→MBRF3.SA 等, 见 `tracker/symbol_migrations.py`)
    导入时自动迁移到接替代码, 无接替码则跳过并说明
- `eodhd.json`: EODHD 付费源 (BYOK, 可选; env `EODHD_CONFIG` 指定路径, token 也可用
  env `TRACKER_EODHD_TOKEN` / `EODHD_API_TOKEN` 注入且优先级更高):
  - 未配置 token 时 `available=false`, 源链完全不受影响; 用 `tracker eodhd status` 看状态
    (输出 token 掩码, 不泄露明文), `tracker eodhd test AAPL` 实打一次行情+最近 7 天历史+基本面
  - 字段: `enabled` (总开关) · `token` · `priority` (历史K线 primary/fallback, 默认 primary,
    在 IBKR/长桥之后、yfinance 之前) · `quotes` (off/fallback/primary, 默认 fallback;
    primary 走 `s=` 批量, 每批 15 个代码, 仍按 ticker 计费) · `fundamentals`
    (off/fallback/primary, 默认 fallback: 先 yfinance, 只补缺失的 PB/市值; primary 先 EODHD) ·
    `adjustment` (adjusted/raw) · `lse_pence` (LSE `.L/.AL` 便士 ÷100, 默认 true) ·
    `lse_gbp_symbols` (英镑计价标的豁免) · `currency_overrides` (EODHD 行情不带币种,
    如 `{"KAP.IL":"USD"}`) · `timeout`
  - 代码映射: Yahoo → EODHD `SYMBOL.EXCHANGE` (AAPL.US / 0700.HK / BP.LSE / SAP.XETRA /
    RY.TO / BHP.AU / 9984.TSE / 005930.KO / PETR4.SA …); 未覆盖市场返回 None 自动跳过
  - 仅接全球股票域; A股/B股/加密不走 EODHD。EODHD 行情不带名称/PB/总市值:
    名称与币种按代码规范兜底, PB/市值仍走原基本面链路
  - 失败一律静默回落下一源; 401/403/404/429 会把可读原因写进 `issues`/报错信息
    (已脱敏, 不含 token)
- `wallet_history.json`: 链上钱包历史净值查询的浏览器配置 (可选; env
  `TRACKER_WALLET_HISTORY_CONFIG` 指定路径, key 也可用 env `TRACKER_EXPLORER_KEY` 注入):
  - `explorer_key`: Etherscan V2 API Key (主要在 Polygon / Arbitrum / BSC 需要)
  - `explorers`: `{链: Etherscan 兼容 API 根地址}`, 指向自建/其它浏览器
  - `blockscout_urls`: `{链: Blockscout v2 根地址}`
  - `max_pages` (每个分页接口最多翻页数, 默认 40) · `max_transactions`
    (Solana 逐笔交易详情上限, 默认 1200) · `timeout`
  - eth/avalanche/tron/solana 无需配置即可用; `tracker init` 会生成模板

## 常见 AI 操作流程

1. **查当前组合与提醒** — 直接问, 用快照:
   ```
   .venv/bin/python -m tracker.cli snapshot --json
   ```
   解读 `summary.total_value`(按 base_currency)、`triggered[]`(阈值触发) 等。

1b. **看历史净值 / 存档 / 回填**:
   ```
   .venv/bin/python -m tracker.cli snapshot --save            # 快照并落一条净值
   .venv/bin/python -m tracker.cli nav --days 90 --json       # 最近 90 天 (base/count/rows)
   .venv/bin/python -m tracker.cli nav --backfill --days 365  # 当前持仓 × 历史收盘价回填
   .venv/bin/python -m tracker.cli nav --backfill --dry-run   # 只预览, 不写库
   ```
   净值库 `<数据目录>/nav_history.db`, 主键 (日期, 基础货币); 同一天重复保存覆盖。
   回填只覆盖没有真实快照的日期 (真实快照优先; 重新回填会更新旧回填行),
   口径为当前持仓数量 × 历史收盘价
   (跨币种按历史汇率折算), **不含历史调仓**, 不能当作真实历史业绩。

1b-2. **看单个链上钱包的历史净值 (不导入组合)**:
   ```
   .venv/bin/python -m tracker.cli wallet-nav eth 0x... --days 90 --json
   .venv/bin/python -m tracker.cli wallet-nav tron T... --base CNY
   .venv/bin/python -m tracker.cli wallet-nav solana H... --max-assets 20
   ```
   口径: 当前余额 + 窗口内链上转账/交易/手续费 → 反推每天余额, 再按
   `SYMBOL-USD` 历史日线与 `USD→基础货币` 历史汇率折算。
   eth/avalanche/tron/solana 零 API Key; polygon/arbitrum/bsc 可在
   `wallet_history.json` 配置 `explorer_key` (Etherscan V2, 或 env
   `TRACKER_EXPLORER_KEY`) 或 `explorers`/`blockscout_urls`。
   TRX 质押/解冻中的余额不计入; 未识别/低估值代币优先跳过, 但窗口内真实出现
   转账的代币仍可能参与估值; 资产超过 `--max-assets`
   时按当前估值保留大头, 跳过项见 `notes`。

1c. **预热缓存 (可选, 让后续命令秒回)**:
   ```
   .venv/bin/python -m tracker.cli warm                       # 行情/汇率/日历/持仓K线/估值预热一次
   .venv/bin/python -m tracker.cli warm --symbols AAPL TSLA   # 额外代码也预热
   .venv/bin/python -m tracker.cli warm --interval 300        # 常驻保温 (Ctrl+C 停止)
   ```
   `warm` 不依赖 Streamlit 进程, 与页面共用同一个 `var/quotes_cache.db`;
   默认覆盖行情+汇率+财经日历+持仓最近 14 个月日K+估值快照, 可用 `--quotes-only` /
   `--calendar-only` 缩小范围。行情全量约 30s, 常驻建议 300–600s; 每轮结束
   会立即 flush 健康事件, 健康页无需等攒满 20 条。

2. **查某只股票行情**:
   ```
   .venv/bin/python -m tracker.cli quote AAPL 0700.HK --json
   .venv/bin/python -m tracker.cli quote AAPL --longport --json   # 指定走长桥行情
   ```

3. **查汇率**:
   ```
   .venv/bin/python -m tracker.cli fx USD CNY EUR --json
   ```

4. **加自选 + 设阈值** (记住用 `--list` 指定归属列表, 阈值按基准指标解释; `--metric` 可选 price/pb/mcap/dividend_yield):
   ```
   .venv/bin/python -m tracker.cli watchlist add NVDA --list 科技,美股 --name 英伟达 --upper1 260 --note 关注
   .venv/bin/python -m tracker.cli watchlist add 600036.SS --metric pb --upper1 1.2 --note 银行
   .venv/bin/python -m tracker.cli watchlist add AAPL --metric mcap --upper1 4000000000000 --note 市值
   .venv/bin/python -m tracker.cli watchlist add 601398.SS --metric dividend_yield --lower1 4 --note "TTM 股息率"
   ```
   已存在代码会合并列表/更新阈值, 不会重复。mcap 阈值按当地货币绝对金额;
   dividend_yield 阈值按百分数 (4 = 4%), 数据源为 Yahoo TTM 股息率 (EODHD 兜底);
   想离线固定口径可手写条目 `mcap` / `dividend_yield` 键 (覆盖行情/数据源取值)。
   清空某个阈值用显式开关 (阈值必须为正数, 0/负数会被拒绝):
   ```
   .venv/bin/python -m tracker.cli watchlist add AAPL --clear-lower2
   .venv/bin/python -m tracker.cli watchlist add NVDA --clear-upper1 --clear-upper2
   ```

4b. **只看触发阈值**:
   ```
   .venv/bin/python -m tracker.cli watchlist triggered            # 仅输出到达阈值的标的
   .venv/bin/python -m tracker.cli watchlist triggered --json     # triggered 数组 + count
   ```

5. **删自选**:
   ```
   .venv/bin/python -m tracker.cli watchlist remove NVDA
   ```

5b. **管理持仓** (增删改持仓, `--quantity` 必填, `--avg-cost` 按当地货币):
   ```
   .venv/bin/python -m tracker.cli portfolio list --json          # 查看持仓
   .venv/bin/python -m tracker.cli portfolio add AAPL --quantity 10 --avg-cost 180
   .venv/bin/python -m tracker.cli portfolio add 0700.HK --quantity 100 --avg-cost 330  # 港股代码自动归一
   .venv/bin/python -m tracker.cli portfolio remove NVDA
   .venv/bin/python -m tracker.cli portfolio set-base USD          # 修改基础货币
   ```
   已存在代码会更新数量/成本, 不会重复。

6. **搜索代码/名称** (不确定规范代码时先搜, 结果可直接喂 quote/kline/compare):
   ```
   .venv/bin/python -m tracker.cli search 腾讯 --json
   .venv/bin/python -m tracker.cli search 700 --limit 5        # 纯数字补零命中港股 0700.HK
   .venv/bin/python -m tracker.cli search maotai --exact       # 宽松输入→唯一最佳匹配
   ```

7. **导出监控阈值报告** (按列表分组: 现价/上下限/距阈值%/状态/触发汇总, 可写文件):
   ```
   .venv/bin/python -m tracker.cli report -f md            # 终端打印 markdown
   .venv/bin/python -m tracker.cli report -f json -o report.json   # 机器可读, 写文件
   .venv/bin/python -m tracker.cli report -f csv -w 科技    # 只看某列表, CSV(带BOM)
   ```
   `report` 参数: `-f md|csv|json`(默认 md) · `-w <列表>`(范围过滤) · `-o <文件>` · `--sort default|severity|change_desc|change_asc`。
   `--sort severity` 排序 (即触发项排前): 上限 II > 上限 I > 下限 II > 下限 I > 区间内 (深跌破重于浅跌破)。

8. **查历史涨跌**:
   ```
   .venv/bin/python -m tracker.cli history AAPL --months 12 --rows 5
   ```

8b. **看K线** (plotly 蜡烛图, 输出 <数据目录>/var/kline_<代码>.html (点号转下划线, 如 `var/kline_0700_HK.html`); K线有独立磁盘缓存 TTL 30 分钟):
   ```
   .venv/bin/python -m tracker.cli kline AAPL --months 12 --ma 5,20,60
   .venv/bin/python -m tracker.cli kline 600519.SS --period weekly --open   # 周K + 自动开浏览器
   .venv/bin/python -m tracker.cli kline 0700.HK --ratio NPN.JO --ratio-fx  # 比值K线 (腾讯÷南非报业)
   ```
   支持 `--period daily|weekly|monthly`、`--no-volume`、`--refresh`（穿透页面/磁盘 K线缓存与负缓存）、`--json`。**比值K线**: `--ratio 分母代码` 把「位置参数代码 ÷ 分母」的比值画成 OHLC 蜡烛图, `--ratio-fx` 在跨币种时按历史汇率调整; `--json` 的 `data[]` 仍是 open/high/low/close/volume, 另有 `ratio` 元信息 (numerator/denominator/fxAdjusted/fxPair/fxMissing); 两标的原生周期不同时自动取较粗一档 (如分母只有周K → 整图周K); 比值无成交量语义, HTML/页面自动隐藏成交量副图。页面侧 K线是独立页面: `streamlit run tracker/ui/app.py` 后侧边栏「K线」, 可查任意代码, 输入后才取数 (不预加载); 页面上方「比值K线」开关 + 分母代码输入框对应同一功能。页面「范围」模式与指数K线/对比页范围下拉为 3/6/12/24/36/60 个月 (最长 5 年; 滑动模式本就一次加载上市以来全量历史); IBKR 源历史K线按 ≤365 天窗口分块拼接 (单次请求上限), 5 年区间同样可用。

8c. **多股对比 / 指数K线**:
   ```
   .venv/bin/python -m tracker.cli compare AAPL 0700.HK 600519.SS --json   # 归一化序列+区间涨跌
   .venv/bin/python -m tracker.cli compare 601155.SS 1030.HK --ratio 601155.SS 1030.HK  # 额外比例线
   # 比例线: --ratio 分子 分母 (须在对比代码中), 默认是原币报价的直接比值;
   #         --ratio-fx 打开历史汇率调整; --json 的 ratio 字段含均值/区间涨跌/序列
   # compare 与 kline 参数对齐, 均支持 --ibkr / --longport 前置源开关;
   # --refresh 穿透页面/磁盘 K线、市值/基本面与比例线历史汇率缓存
   .venv/bin/python -m tracker.cli compare 0700.HK 600519.SS --metric mcap        # 市值对比 (统一折算基础货币)
   .venv/bin/python -m tracker.cli compare AAPL NVDA --metric mcap --currency USD # 指定折算币种
   # 市值模式口径: A股=东财历史总市值 (真实日频); 美股/港股等=历史股本×收盘价
   # (yfinance shares_full, 股本已按拆股比例换算到复权价口径); 股本不可得时按
   # 当前市值×价格比例近似 (--json sources 有标注);
   # 序列币种跟随实际报价币种 (.IL / 港股美元柜台按数据源自报), 再统一折算;
   # crypto/指数无市值语义会被跳过并告警; --raw 不归一化 (图表按亿显示, JSON 为原值)
   .venv/bin/python -m tracker.cli index-kline IX.DXY --months 12 --json   # 指数K线数据
   .venv/bin/python -m tracker.cli index-kline --list          # 全部已收录指数 (按分组)
   .venv/bin/python -m tracker.cli index-kline --list --json   # 机器可读目录 (code/name/group)
   ```
   指数代码规范 IX.<KEY>, 支持哪些指数用 `--list` 查 (含分组, 勿凭记忆硬编码清单)。

   页面侧「K线」页有三个子功能 tab: 单只查询 / 走势对比 (归一化折线, 任意代码, 可切「指标: 股价/市值」) /
   加密货币对比 (仅 BASE-QUOTE 代码, 原始价格不归一化, 每币一个独立窗格蜡烛图,
   共享时间轴与十字光标)。加密货币对比仅 UI 提供, 无对应 CLI 子命令。
   走势对比页的「比例线」为可选开关 (默认关闭): 打开后选分子/分母两代码,
   同图叠加比值线 (具体比值不归一化, 独立纵轴, 虚线=区间均值),
   跨币种默认原币比值, 可切换「汇率调整」。

   **基本面 (`/fundamentals` 页面 + `fundamentals` CLI)**:
   - 估值指标: 任意股票的最新 PE(TTM)/PB/股息率/5 年平均股息率、最近财报官方原文链接
     (A股/北交所/港股/美股/澳股/英股/日股/韩股), 以及 A股/港股/美股历史 PE/PB 曲线与分位。
     CLI 与页面同源: `fundamentals 601398.SS`, `fundamentals AAPL --filings --json`,
     `fundamentals 0700.HK --history pe --months 60`。估值/财报快照落 SQLite `json_cache` (6h),
     进程重启不重复回源; `--refresh` 穿透缓存。yfinance 失败时 A/H 用东财实时行情兜底
     (现价/PB/市值 + 动态 PE), 其它市场在配置 EODHD 时用 EODHD 基本面兜底;
     动态 PE 作为独立字段 `pe_dynamic` / 「PE (动态)」展示, 不与 PE(TTM) 混用。
   - AH 溢价: 单只 A+H 股票的溢价率曲线, 口径 `A股收盘 ÷ (H股收盘 × HKD→CNY 历史汇率) − 1`
     (正值=A 股溢价, 0%=同价)。股票对目录来自东财 AH 比价 (失败退回内置常见对), 也可手动输入
     A/H 代码; A/H 历史都优先 akshare 前复权, H 休市日取最近收盘。AH 子视图仅 UI。

9. **IBKR / 长桥同步 / 导入持仓** (IBKR 需本机 Gateway 在线; 长桥需先 `longport-login`, 无凭据则报错回退):
   ```
   .venv/bin/python -m tracker.cli import ibkr --dry-run        # 预览 IBKR 账户持仓
   .venv/bin/python -m tracker.cli import ibkr --mode live      # 实盘追加导入
   .venv/bin/python -m tracker.cli longport-login               # 长桥 OAuth 登录 (浏览器授权)
   .venv/bin/python -m tracker.cli import longport --dry-run    # 预览长桥持仓 (港股/美股/沪深)
   .venv/bin/python -m tracker.cli watchlist import-longport --dry-run  # 预览长桥自选分组导入 (分组→列表, 代码归一)
   .venv/bin/python -m tracker.cli watchlist import-longport            # 追加合并到 watchlist.json (--overwrite 覆盖)
   .venv/bin/python -m tracker.cli import wallet eth 0x... --dry-run   # 链上余额预览 (eth/bsc/polygon/arbitrum/avalanche/tron/solana)
   .venv/bin/python -m tracker.cli import file 持仓.csv --dry-run      # A股券商 CSV/Excel 预览
   .venv/bin/python -m tracker.cli sync --dry-run               # 兼容入口, 等价 import ibkr (缺省追加合并)
   ```
   `import` 子命令默认追加合并 (按代码更新数量/成本, 其余保留); `--overwrite` 覆盖全部;
   写盘为原子操作, 不再自动生成 `.bak` (历史遗留的同名备份仍可用于损坏恢复)。
   兼容入口 `sync` (→import ibkr) 同口径: 缺省追加合并, `--overwrite` 覆盖全部, `--append` 为兼容 no-op。
   并发写安全: 所有写盘路径走 `storage.edit_portfolio/edit_watchlist` 锁内读-改-写
   (跨进程 flock + 进程内 RLock, 锁文件 `<path>.lock`), 并发保存不会互相覆盖; 锁等待超 30s 报
   `DataFileLocked` 可读错误而不是静默丢更新。
   钱包多来源台账: 手工在页面/`portfolio add` 改总数量后, 该条目 `source_quantities` 会作废
   (避免下次导入把旧分量加回), `import_source` 保留, 同来源后续导入仍按覆盖该来源处理。
   券商文件导入 (`import file` / `ashare_sync`): 解析 CSV/Excel (CSV 自动尝试
   utf-8-sig/utf-8/gbk/gb18030; Excel 需 openpyxl, 缺失给提示); 6 位代码含可转债
   (4/8/920→.BJ, 5/6/9 及 110/111/113/118→.SS, 其余含深市 12x 转债→.SZ), 接受
   SH/SZ/BJ 前缀; Excel 丢前导零 1~4 位自动补零 (5 位拒绝); 数量列优先总持仓
   (可用余额仅兜底), 数量 0 跳过; 成本列可缺失, 0 合法; 列名会剥单位后缀模糊匹配;
   解析失败的行记入 `skipped`。导入文件可能含敏感信息, 用完删除且勿提交版本库。
   Gateway 端口由 `ibkr.json` 的 `mode` 决定: paper=4002 / live=4001; 显式 `"port"` 优先; env `IBKR_MODE` 可临时覆盖。
   长桥行情: 各取数子命令加 `--longport` (如 `quote AAPL --longport`), 或 settings.json `"use_longport": true`。

10. **EODHD BYOK 配置/自检** (可选付费源, 未配置 token 时不要动任何开关):
    ```
    .venv/bin/python -m tracker.cli eodhd status                 # 是否可用 / token 掩码 / 角色
    .venv/bin/python -m tracker.cli eodhd test AAPL 0700.HK      # 实打一次行情 + 最近 7 天历史 + 基本面
    .venv/bin/python -m tracker.cli eodhd status --config /data/eodhd.json --json
    ```
    改配置: 编辑数据目录 `eodhd.json` (模板 `tracker/templates/eodhd.example.json`),
    或 `export TRACKER_EODHD_TOKEN=...`; 开关变更后建议 `cache clear` 或重启 streamlit
    (K线缓存键含 EODHD 角色签名, 但实时行情缓存只按代码).

11. **清缓存** (数据源限流/数据过期时):
    ```
    .venv/bin/python -m tracker.cli cache clear
    .venv/bin/python -m tracker.cli warm          # 清完立即回填, 避免后续命令逐个阻塞
    ```

## 注意事项

- 非美股行情普遍延迟 15-30 分钟, 免费数据源无 SLA; 加密货币 Binance 为实时数据。
- 行情/汇率失败时会打印 `⚠ 问题` 或 JSON 里 `issues`/`missing`, 属正常降级, 不是 bug。
- A股默认走 akshare (无需 `--akshare`); `--akshare` 开关现在仅影响港股数据源顺序。
- 长桥 (LongBridge): `pip install longbridge` 为可选依赖 (旧 `longport` SDK 自动回退); 未安装/未配置时 `--longport` 与 `import longport`
  报可读错误并回退默认数据源。新 SDK 与 longbridge CLI 共享 `~/.longbridge/openapi/tokens/<client_id>` 登录态。UI 登录引导页在「导入」页长桥标签, 状态经 var/longport_oauth_state.json。
  授权子进程会独占 longport.json 的 callback_port (默认 60355), 同一端口只能跑一个登录流程。
- EODHD: BYOK 付费源, 免费套餐 20 次/天; `quotes=primary` 走批量但每个代码仍算 1 次调用
  (自选多时注意额度), `fundamentals=primary` 也逐代码消耗调用。LSE `.L/.AL` 默认按便士 ÷100;
  英镑计价标的用 `lse_gbp_symbols` 豁免。行情不带币种, `.IL`/港股美元柜台等用
  `currency_overrides`。未配置 token 时 `eodhd status` 的 reason 会说明原因, 源链自动跳过
  (不是故障)。`eodhd test` 会同时测行情/历史/基本面三项。
- Binance 对部分数据中心 IP 有限流; 失败自动降级 Gate.io → Hyperliquid → yfinance。
  搜索全部为在线接口; 中文查询仅东财 suggest 支持 (A股/北交所全量, 美股/港股域只认领港股行),
  美股/港股/crypto 直接搜中文名基本无结果。
- 取数失败的代码进进程内负缓存 (5 分钟 TTL 内跳过重试), 报「近期全部数据源失败 (负缓存)」属预期行为。
  显式指定 `--akshare` / `--ibkr` / `--longport` / `--crypto-source` 或 `--refresh` 会先清掉该负缓存,
  立即用新源重试。
- 修改 `portfolio.json`/`watchlist.json` 后如需页面生效, 让用户在页面点「重载」或重启 streamlit。
- 单元测试: `.venv/bin/python -m pytest tests/ -q` (纯逻辑, 不联网)。
