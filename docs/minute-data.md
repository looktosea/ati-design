# 分钟 K 线接入

ATI 的分钟采集独立于报价采集和推荐发布。实时服务使用 Tushare `rt_min`，需要 `TUSHARE_TOKEN` 和“A股分钟RT”权限。历史回补使用 Tushare `stk_mins`，需要独立的“A股历史分钟”权限。当前环境未配置获授权的 Tushare 令牌。Tushare 文档示例覆盖 `.SH`、`.SZ`，并另有 `.BJ` 代码规范。北交所分钟响应、市场实际覆盖率以及数据抵达延迟须用授权账号实测。 [实时分钟文档](https://tushare.pro/document/2?doc_id=374) [历史分钟文档](https://tushare.pro/document/2?doc_id=370) [代码规范](https://tushare.pro/document/1?doc_id=14)

扶摇公开历史 K 线支持日、周、月周期。客户端高频动向契约只描述动向指标，且文档明确该能力暂不开放端外接入。 [扶摇行情文档](https://fuyao.aicubes.cn/docs/mcp/tools/get_a_share_prices_historical_batch/) [扶摇高频动向文档](https://fuyao.aicubes.cn/docs/api-reference/high-frequency/)

BaoStock 是可选的沪深历史来源，使用其公开 Python SDK 的匿名登录和原始价分钟 K 线接口。此适配器只查询沪深股票。当前 VPS 匿名登录曾出现 `10002007` 网络接收错误，之后成功读取 `600000.SH` 和 `000001.SZ` 在 2026-12-18 的各 48 根原生 5 分钟线和各 4 根原生 60 分钟线。公开证券目录查询北交所样本方大新材返回空结果，北交所分钟数据仍未验证。米筐 RQData 是另一种受权方案，官方说明提供历史及实时 A 股分钟线，需确认北交所覆盖及账号权限。 [BaoStock SDK](https://pypi.org/project/baostock/) [BaoStock 沪深股票代码](https://www.baostock.com/mainContent?file=stockBasic.md) [RQData 文档](https://www.ricequant.com/doc/rqdata/python/)

## 盘中分钟源验收

当前可用的扶摇行情快照、BaoStock 历史 K 线和策略分钟线各有独立用途。快照只提供采集时刻的观测值，历史回补保留当次实际接收时刻。BR、OR、DV 当轮所需的尾盘 K 线要由有权使用的盘中分钟源提供，并在该轮截点前收到。

| 盘中方案 | 文档能力 | 本项目实测状态 |
| --- | --- | --- |
| [Tushare 实时分钟](https://tushare.pro/document/2?doc_id=374) | 原生闭合 K 线，支持 5/15/60 分钟。每次最多 1,000 条，可请求多股，单位为股和人民币元。 | ATI 已有适配器。需开通“A股分钟RT”。沪深北实际覆盖率、权限与截点前到达率待验证。 |
| [TickFlow 标的池分钟线](https://docs.tickflow.org/zh-hans/api-reference/k%E7%BA%BF%E6%95%B0%E6%8D%AE/%E6%8C%89%E6%A0%87%E7%9A%84%E6%B1%A0%E6%9F%A5%E8%AF%A2%E6%9C%80%E6%96%B0%E4%BA%A4%E6%98%93%E6%97%A5%E7%9A%84%E5%88%86%E9%92%9Fk%E7%BA%BF%EF%BC%88%E6%A0%87%E7%9A%84%E6%B1%A0%E6%97%A5%E5%86%85%E5%88%86%E6%97%B6%EF%BC%89.md) | `CN_Equity_A` 对应沪深京。一次按标的池返回今日 OHLCV、成交额和毫秒时间戳，需相应盘中标的池权限。 | 该公开免费端点提供日线和标的信息。盘中分钟标的池接口需单独开通权限，本项目暂无已授权的 Key。 |
| [KlineShare 全市场分钟 K](https://data.klineshare.cn/docs/market/#market-kline-v2) | gzip 全市场原生 1 分钟 OHLCV，每只最多最近 5 根，支持沪深北。采集完整连续的真 1 分钟棒后可合成 5/15 分钟棒。 | 需独立开通 `market_kline_v2` 与 API Key。本环境未实测。 |
| [迅投 XtQuant](https://dict.thinktrader.net/nativeApi/code_examples.html?id=7zqjlm) | 持有权限的 MiniQMT 或 Token 可通过 `get_full_kline` 取得最新交易日 K 线。文档样例为 VIP 开启 SH/SZ/BJ 行情镜像。 | 当前未配置获授权的行情网关。 |
| [通达信 TdxAiData](https://help.tdx.com.cn/quant/docs/markdown/mindoc-1hjbgqpdhv114.html) | Linux 可接入付费独立数据接口。K 线支持批量代码和 1/5/15/60 分钟。个股量为股，额为万元，入库时须换为人民币元。客户端普通 Level 2 的分钟对齐下载限盘后，专业版才支持盘中。 | 当前未配置数据服务 Key。需实测北交所样本、整池规模及当前闭合分钟的可用性。 [K 线字段及客户端限制](https://help.tdx.com.cn/quant/docs/markdown/mindoc-1ctuhthaq5qmg/mindoc-1h10g60jt68sc.html) |

拿到授权后，先使用 `600000.SH`、`000001.SZ`、`920163.BJ` 核对三个市场。确认时间戳代表 K 线开始或结束、OHLC、成交量单位和成交额单位。按标的池试采时记录每个交易所的预期数、实际收到的闭合 K 线数及接收延迟。只有真实完整区间可以合成更大周期。各轮严格按实际接收时间判断行是否可见。已有权限的个人研究客户端若能导出原生分钟线，可经 `python3 -m ati picker-ingest` 按现有 JSONL 契约导入，并保留真实接收时间。盘后下载的数据只在接收之后可见。 [JSONL 行情输入](picker-inputs.md)

## 小样本验证

凭据通过环境注入。探测只使用配置的接口和账号权限。Tushare 个人权限表列出实时分钟 1000 元/月、每分钟 500 次、每次最多 300 家。指数实时日线和指数历史分钟使用独立权限。 [权限表](https://tushare.pro/document/1?doc_id=290) [指数历史分钟](https://tushare.pro/document/2?doc_id=419)

在实际交易日的目标窗口结束后、指定截点到来前，用只读探测核对沪深北三个样本的窗口、量额及实际接收时间。以下日期是示例，运行时改为实际交易日。无论是否收到可用数据，探测均不需要数据库。

```sh
python3 -m ati.data.minute_refresh probe --minutes 5 \
  --bar-end 2026-12-18T14:25:00+08:00 --cutoff 2026-12-18T14:30:00+08:00
```

```sh
python3 -m ati.data.minute_refresh refresh --symbols 600000.SH,000001.SZ,920163.BJ
python3 -m ati.data.minute_refresh backfill --provider tushare --start 2026-12-17 --end 2026-12-18 --minutes 60 --symbols 600000.SH,000001.SZ,920163.BJ
python3 -m ati.data.minute_refresh backfill --provider baostock --start 2026-12-17 --end 2026-12-18 --minutes 60 --symbols 600000.SH,000001.SZ
```

BaoStock 命令需在隔离的 Python 环境安装 `baostock`。实时探测要在沪深京交易日的采集窗口执行。核对结果中的沪、深、京请求数和有效数，以及具体 K 线结束时间。命令默认从 ATI 的有效证券主表选择标的。相同代码和分钟窗口已入库后，实时刷新只请求剩余标的。历史回补使用相同日期、周期与标的，收到 `resume_after` 时追加 `--start-after` 续跑，并按 `failures` 单独重试实际失败的标的。历史请求一次限一个标的和至多 61 个日历日。

## 实时服务与保留

`scripts/systemd/ati-minute.service` 和 `ati-minute.timer` 是可独立安装的样例。安装前将服务中的 `User`、`Group`、`WorkingDirectory` 和 Python 路径指向 ATI 专用账户与代码目录。在仅该服务账户及管理员可读的 `/etc/ati/minute.env` 中配置 `TUSHARE_TOKEN` 和 `ATI_DATABASE_URL`。令牌不可用时保持定时器停用。

实时服务只请求尾盘需要的 5/15 分钟窗口和每天四根 60 分钟线。读取和写入保留真实接收时间。14:50 当轮只能读取 14:50 截点已收到的记录，刚闭合的 K 线可能到达较晚。历史回补记录本次接收时间，因此可供之后的运行使用；过去截点的回放仍只有当时可取得的数据。

默认单次实时刷新最多 48 次串行请求、单次响应最多 2 MB、每批最多 300 只、网络请求预算 35 秒。HTTP 429 或认证拒绝会停止本轮请求。数据库所在分区剩余空间低于 `ATI_MINUTE_MIN_FREE_MIB` 时暂停采集，默认 512 MiB。共享 40 GB VPS 可设为 3072 MiB。样例服务分批清理本采集器的 5/15 分钟数据至最近 10 个日历日，60 分钟数据至最近 60 个日历日。需要长期复盘时保留单独的授权归档或备份，超过保留期的采集记录会被清理。剩余空间低于采集阈值时，仍可分批清理本采集器的过期记录，清理需要至少 256 MiB 预留空间供 SQLite 日志使用。清理释放的 SQLite 页供后续写入使用，数据库文件大小可能保持不变。

```sh
python3 -m ati.data.minute_refresh prune
```


## BaoStock 收盘后续跑

使用隔离 Python 环境安装 `baostock`，然后执行以下命令：

```sh
python3 -m ati.data.baostock_backfill --daily-limit 12000 --gap 1 --max-requests 450 --wall-seconds 520 --prune
python3 -m ati.data.baostock_backfill --status
```

正常运行只读取 ATI 证券主表中的沪深代码。初始化对每只证券一次查询 10 日保留窗口内的缺失交易日，并单独查询较早的原生 60 分钟线，默认回看 54 个日历日。后续只请求新增或未处理的日期。已有的单日任务作为续跑依据，未执行的单日任务可以合并为连续交易日查询。历史 15/60 分钟合成只使用连续、完整的真 5 分钟线。行情快照只反映观测点价格，分钟最高价和最低价来自真实 K 线。

队列、重试和每日请求额度保留在 ATI 数据库。运行中断后会从未完成的任务继续，已入库的 K 线保持原接收时间。每天 20:00（北京时间）后可尝试当天已结束的交易时段。如果供应商当日数据仍缺失，按任务限额重试当天。停牌或无法验证的数据在覆盖和失败状态中显示。 `--status` 显示沪深维度的计划数、已获取区间、最近一天的有效 K 线数和额度。

`scripts/systemd/ati-baostock-history.service` 和 `ati-baostock-history.timer` 提供独立部署样例，默认在北京时间 19:00–次日 08:50 每分钟检查是否有可运行的任务。服务使用 `/etc/ati/baostock.env` 配置 ATI 数据库和剩余空间阈值。请调整系统账户、目录和可选 SDK 的虚拟环境路径。ATI 的手动 BaoStock 查询和后台进程使用同一个主机锁，直至 SDK 登出完成。常规间隔 1 秒，首次引导可在供应商规则和本地额度内设更低的 `--gap`，最小 0.2 秒。连接超时依次退避 30 秒、2 分钟、5 分钟、15 分钟和 60 分钟，成功获取响应后重置。每次重试使用独立的连接，且暂停状态在重启或跨日后继续生效。收到服务限制代码 `10001011` 后，按本自然年记录的次数每次累计 6 小时。暂停结束后按正常串行流程恢复。如果再次收到明确限制，按累计次数延长下一次暂停。 [BaoStock 访问规则](https://www.baostock.com/blacklist)

可在非盘中时段定点补查 10 日保留期内的原生 15/60 分钟窗口。只请求有当日已验收日线成交证据、存在无法从现有低周期数据完整合成且没有有效同周期记录的沪深标的。入库逐窗口校验 OHLC、股数与成交额，并保留本次实际接收时间。该入口只写 15/60 分钟线，共用后台的串行锁、请求额度和退避状态。

```sh
python3 -m ati.data.baostock_backfill --repair-date 2026-12-29 --symbols 000837.SZ,300812.SZ
```

达到运行预算时，可用相同日期和标的列表追加 `--start-after`，参数取返回的 `last_completed`。重复核查时无需指定游标，已验证并入库的窗口会被跳过。

## 可选迅投网关

迅投收集器使用本项目明确配置的授权网关和分钟 K 线全推权限。设置 `ATI_XTQUANT_HOST` 和 `ATI_XTQUANT_PORT`。按交易日选择一只沪市、一只深市和一只北市成交样本，在授权网关仍有该日原生 5 分钟数据时运行标定。命令只读 ATI 数据库，沪深对照同日有成交的原生 BaoStock 5 分钟线，北市用全部 48 个连续窗口的 OHLC、股数和人民币成交额核对成功采集的不复权日线。命令只为可唯一匹配的市场生成口径。 [迅投行情接口](https://dict.thinktrader.net/nativeApi/xtdata.html)

```sh
python3 -m ati.data.xt_minute_calibration --date 2026-12-18
python3 -m ati.data.minute_refresh refresh --provider xtquant --xt-contract /etc/ati/minute-xtquant-contract.json
```

检查标定输出中的样本、对照来源和匹配数量后，把 `contract` 对象保存到单独的 JSON 文件。也可根据供应商明确确认的网关契约填写相同结构，逐市场指定 `timestamp_label`（`start` 或 `end`）、`volume_unit`（`shares` 或 `lots100`）、`amount_unit`（`CNY`）及可追溯的 `evidence`。只查询有明确口径的市场，接口自身按实际接收时间落盘。手动导入与定时器都应使用同一份网关契约。Tushare 实时分钟仍可独立使用。

可按需安装 `scripts/systemd/ati-minute-xtquant.service` 和 `ati-minute-xtquant.timer`，在 `/etc/ati/ati.env` 配置数据库，在共用的 `/etc/ati/xtquant.env` 配置授权网关及 `ATI_XTQUANT_MINUTE_CONTRACT`。服务使用 `/opt/ati/.venv-xt/bin/python`。定时器从上午开始收集原生 5 分钟棒，ATI 用同源连续窗口合成 15/60 分钟线。迅投入口须见到同股真实后继窗口才收录当前棒，午间最后一根等待下午首根，当日 15:00 最后一根由另有确证的分钟源或盘后历史回补覆盖。
