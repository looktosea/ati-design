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
