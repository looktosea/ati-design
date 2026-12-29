# 四策略行情输入

`python -m ati schedule` 读取已有的交易日历。交易日从北京时间 14:00 开始存档Fuyao全市场报价。之后在每个五分钟截点前一分钟请求行情，给接口留出接收时间。原始响应、实际接收时间和供应商时间戳随批次入库。运行选股时，只使用截至该轮截点已经收到的记录。累计报价可计算实时 VWAP 和采样点收益。它无法提供区间最高价、最低价或完整分钟 K 线。

```bash
python -m ati foundation
python -m ati history --codes 600000.SH,000001.SZ --start 2025-01-01 --end 2026-11-30
python -m ati index-history --index-ids 000985.SH,881108.TI --start 2025-01-01 --end 2026-11-30
python -m ati picker-collect --at 2026-12-18T14:45:00+08:00
python -m ati picker-ingest verified-input.jsonl
python -m ati run --cutoff 2026-12-18T14:50:00+08:00 --mode REPLAY --scope research-2026q4
```

上面的日期是格式示例。实时采集须在所填时点附近执行。日线初始化可以使用现有的Fuyao批量历史入口，或者以同一 JSONL 契约导入经核验的批量日线。单次Fuyao请求按最多 10 只证券分批，示例只演示两个代码。完整 A 股历史、近期快照及明确的股票身份是正式运行的输入要求。正式模式使用经完整性检查的沪深北实时采集范围，至少 95% 覆盖新鲜报价与所需日线。日线门槛为最近 250 个交易日，新上市个股按上市后的可用交易日计算。研究范围由当时已知的身份记录中的 `scope_id` 确定，`--scope` 用于 `REPLAY`。

### JSONL 记录

每行一个对象，文件以一个事务导入。相同记录重复导入会计为 `unchanged`，同源同时点的冲突会回滚。所有时间包括 UTC 偏移。填写实际接收时间 `received_at`，例如今天下载旧数据，接收时间应填今天。可选的 `decision_cutoff` 表示该档案的使用时间下限，省略时使用接收时间。历史回放依赖真实档案及当时的接收时间。

- `identity` 提供证券名称、有效期、交易状态、ST 状态、重大事件状态和行业对应指数。未确认的风险值可以保留 `UNKNOWN`。对接实时风险源时，交易状态、涨跌停价等每日变化的字段随报价输入。归档的状态变更以新接收时间作版本，保证历史重放仍看到当时已知记录。
- `quote` 提供当前报价。个股 `kind` 为 `STOCK`，基准和行业指数为 `INDEX`。成交量单位为股，成交额为人民币元。报价中的量额是当日累计量，用于计算当日 VWAP。
- `bar` 提供 `1m`、`5m`、`15m`、`60m` 或 `1d` OHLC 数据。区间量额分别使用股和人民币元。分钟线使用 `RAW` 口径，完整连续的同源短周期可以聚合成长周期。日线可使用 `RAW`、`FORWARD` 或 `BACKWARD`，每条历史序列使用统一口径。沪深北 K 线按北京时间 09:30–11:30 和 13:00–15:00 对齐，日线统一使用 09:30–15:00。

```jsonl
{"record_type":"identity","security_id":"600000.SH","name":"示例证券","listed_date":"1999-11-10","is_st":false,"industry":"银行","industry_index_id":"881155.TI","scope_id":"research-2026q4","valid_from":"2026-12-18T09:00:00+08:00","event_time":"2026-12-18T09:00:00+08:00","received_at":"2026-12-18T09:00:01+08:00","source":"verified-provider"}
{"record_type":"quote","kind":"STOCK","security_id":"600000.SH","last_price":10.25,"prev_close":10.1,"volume_shares":12000000,"turnover_cny":122400000,"trade_status":"TRADING","risk_status":"LOW","limit_down":9.09,"limit_up":11.11,"event_time":"2026-12-18T14:49:40+08:00","received_at":"2026-12-18T14:49:42+08:00","source":"verified-provider"}
{"record_type":"bar","security_id":"600000.SH","timeframe":"5m","price_basis":"RAW","bar_start":"2026-12-18T14:40:00+08:00","bar_end":"2026-12-18T14:45:00+08:00","event_time":"2026-12-18T14:45:00+08:00","received_at":"2026-12-18T14:45:01+08:00","source":"verified-provider","is_complete":true,"open":10.15,"high":10.25,"low":10.12,"close":10.22,"volume_shares":50000,"turnover_cny":510000}
```

默认市场基准为 `000985.SH`。指数 K 线使用同一 `bar` 格式，`security_id` 填指数代码。行业上下文可使用导入身份中的 `industry_index_id`，或已存档的Fuyao行业成分。当前常规Fuyao快照缺少明确交易状态、涨跌停价格和真实分钟 OHLC。输入不足的策略会显示数据不足，具备所需输入且没有证券通过资格筛选的策略会显示无候选。

### 生产数据来源

| 输入 | 已公开的扶摇能力 | 核验要求 |
| --- | --- | --- |
| 名称、交易所、上市日 | 标的列表返回 `name`、`exchange`、`list_date`。 | 代码表的名称可识别明确的 ST 或退市风险标记。交易状态、涨跌停价格与风险事件须单独核验。[标的列表](https://fuyao.aicubes.cn/docs/api-reference/ticker-list/) |
| 决策时点的个股行情 | 全市场快照给出最新价、前收盘、当日开高低和累计量额。 | 同一快照批次需覆盖沪深北。成交状态、涨跌停价、分钟 OHLC 由有授权的来源补齐，随报价或当日有效身份导入。[股票行情](https://fuyao.aicubes.cn/docs/api-reference/prices/) |
| 重大风险事件 | 扶摇事件库目前限同花顺 AI 客户端使用。涨跌停和炸板榜单记录已触及特定价位的证券。 | 重大风险状态需由可审计的公告或授权风险数据提供。榜单缺席和新闻缺席均不能作为低风险依据。[资讯事件库](https://fuyao.aicubes.cn/docs/api-reference/news-events/) [涨跌停与炸板](https://fuyao.aicubes.cn/docs/api-reference/limit-up-data/) |
| 行业归属 | 行业目录、当前成分和当前个股反查均有公开契约。 | 把当时获取的成分按实际接收时点归档。归属存在多个候选且缺少有效主行业证据时，使用明确的 `industry_index_id` 补齐。[指数与板块接口](https://fuyao.aicubes.cn/docs/api-reference/a-share-index/) |
| 市场基准和行业行情 | 指数快照按代码批量查询。指数历史接口提供日线，批量每组最多 10 个代码。 | 中证全指覆盖沪深北符合条件的证券。验证供应商返回的基准代码、有效时间与历史数据覆盖，再用于当日市场状态计算。[指数行情](https://fuyao.aicubes.cn/docs/api-reference/a-share-index/) [中证全指资料](https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/detail/files/zh_CN/000985factsheet.pdf) |

`python -m ati csi-history` 用中证指数官网发布的 `000985` 已完成日线初始化约 550 个自然日，也可用 `--recent-days 14` 增量更新。先加载当地交易日历。命令会按交易日过滤图表接口在非交易边界返回的附加点，保留原响应与实际接收时间。指数值以点计，未知单位的量额不入日线观察值。该接口用于已完成日线，盘中基准报价可从获授权的中证指数通或上交所行情网关接入。 [中证指数发布细则](https://oss-ch.csindex.com.cn/notice/20230908165124-%E3%80%8A%E4%B8%AD%E8%AF%81%E6%8C%87%E6%95%B0%E6%9C%89%E9%99%90%E5%85%AC%E5%8F%B8%E8%82%A1%E7%A5%A8%E6%8C%87%E6%95%B0%E8%AE%A1%E7%AE%97%E4%B8%8E%E7%BB%B4%E6%8A%A4%E7%BB%86%E5%88%99.pdf#page=19)

`python -m ati picker-industry-refresh` 通过扶摇按每批最多 100 只股票查询当时的行业关系。也可用 `--codes 600000.SH,000001.SZ` 核验指定股票。供应商只返回一个明确行业时使用该行业。多行业、无行业和已核验的一对一关系分别留档。手头已有授权来源时，可通过带实际接收时间的 `identity` 记录提供已确认的行业。 [同花顺个股反查](https://fuyao.aicubes.cn/docs/api-reference/a-share-index/)

授权补充数据可接入已核验的停复牌、涨跌停价和 ST 状态。Tushare 的 `stk_limit` 提供沪深北每日价格阈值，`suspend_d` 与 `stock_st` 记录有对应状态的证券。对接前需要确认授权、响应覆盖和实际接收时间。每日价格阈值和 ST 清单本身无法证明股票在某个盘中截点仍可交易，也无法证明没有重大风险。 [涨跌停价](https://tushare.pro/document/2?doc_id=183) [停复牌](https://tushare.pro/document/2?doc_id=214) [ST 清单](https://tushare.pro/document/2?doc_id=397)

### Fuyao 日线补齐与每日增量

```bash
python3 -m ati.data.daily_refresh --codes 600519.SH,000001.SZ --index-ids 000985.SH --max-batches 2
python3 -m ati.data.daily_refresh
```

第一条命令验证指定证券、基准及数据库连接。第二条刷新全市场股票、行业指数、基准和交易日历。默认首次回看 550 个自然日，已完成覆盖的股票和指数跳过拉取。持续缺口使用检查点保留并陆续补查，避免每天重取整段历史。提供 `--start` 可以显式重查指定窗口。每请求最多 10 个代码。更新保留实际接收时间及原始批次，回放时可见当时已经收到的版本。每日缺失及停牌可能都表现为当天未返回记录，命令保留缺口。未解决的缺口返回 `PARTIAL` 或 `FAILED` 并输出示例及非零退出码，下一次可继续补齐。配置样例位于 `scripts/systemd`。工作日于北京时间 16:15 刷新并于 08:15 补跑，续做尚未完成的请求。补跑继续沿用检查点。systemd 将 `PARTIAL`（退出码 3）记为任务已执行，缺口仍见日志。命令行保留退出码 3，`FAILED`（退出码 2）及其他执行错误仍标记为服务失败。以现有部署用户、仓库目录及环境文件路径替换样例值。首次全量可能触发服务商日额度，使用 `--max-batches` 分段并查看报告。

[Fuyao 批量日 K](https://fuyao.aicubes.cn/docs/mcp/tools/get_a_share_prices_historical_batch/) · [Fuyao 指数日 K](https://fuyao.aicubes.cn/docs/api-reference/a-share-index/#指数批量历史-k-线) · [Fuyao 日历](https://fuyao.aicubes.cn/docs/api-reference/calendar/)

### 上交所公开风险与停牌证据

`python3 -m ati picker-sse-risk` 可手动归档上交所主板和科创板风险警示、退市整理及近 45 日可查的股票停牌。更早开始的长期停牌可能超出查询范围。工作日 14:00、14:24 的采集任务在行情入库后追加采集。策略读取截点前已收到的当日记录。警示与退市整理分别作为明确风险处理，具有明确交易时段的停牌只在该时段生效。风险输入会在收盘失效。部分失败会保留已核实的来源和未成功的栏目，行情抓取按自己的结果记录。

港交所互联互通文档描述交易规则和持牌行情分发。TickFlow 免费标的元数据虽提供每日更新的涨跌停价，接口契约缺少价格所属交易日和更新时点。上交所部分个股有明确风险和停牌证据，北交所股票日静态资料可验证适用的当日涨跌停价。其他市场仍需核验逐股限价。未列入警示或停牌名单的证券继续按其已验证字段判断。

`python3 -m ati picker-bse-reference` 按本地北交所证券清单归档官网单股资料中的交易日、更新时刻、涨跌停价和停牌标志。可用 `--codes 920087.BJ,920002.BJ` 核验指定股票。盘前采集后可续做未完成的代码。日初状态保留作参考，尾盘可交易性以决策截点前的有效证据判断。 [北交所股票行情](https://www.bse.cn/nq/quotation.html) [交易支持平台数据接口规范](https://www.bse.cn/uploads/6/file/public/202209/20220902201701_kas8vw9r25.pdf)

[上交所风险警示板](https://www.sse.com.cn/disclosure/listedinfo/riskplate/) · [科创板风险提示](https://star.sse.com.cn/disclosure/listedinfo/starriskplate/) · [上交所停复牌信息](https://www.sse.com.cn/disclosure/dealinstruc/suspension/stock/) · [TickFlow OpenAPI](https://docs.tickflow.org/zh-Hans/api-reference/openapi.json)

深交所和北交所的手动命令为 `python3 -m ati picker-szse-halts` 和 `python3 -m ati picker-bse-halts`。定时任务分散在 14:29、14:39、14:49 和 14:09、14:19 的行情采集后。深交所采集明确公告的盘中临停时间，北交所采集明确公告的全天停牌。两者均继续使用同日已经收到且仍在有效期内的记录。
