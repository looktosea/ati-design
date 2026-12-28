# 分钟 K 线接入

ATI 的分钟采集独立于报价采集和推荐发布。实时服务使用 Tushare `rt_min`，需要 `TUSHARE_TOKEN` 和“A股分钟RT”权限。历史回补使用 Tushare `stk_mins`，需要独立的“A股历史分钟”权限。当前环境未配置获授权的 Tushare 令牌。Tushare 文档示例覆盖 `.SH`、`.SZ`，并另有 `.BJ` 代码规范。北交所分钟响应、市场实际覆盖率以及数据抵达延迟须用授权账号实测。 [实时分钟文档](https://tushare.pro/document/2?doc_id=374) [历史分钟文档](https://tushare.pro/document/2?doc_id=370) [代码规范](https://tushare.pro/document/1?doc_id=14)

扶摇公开历史 K 线支持日、周、月周期。客户端高频动向契约只描述动向指标，且文档明确该能力暂不开放端外接入。 [扶摇行情文档](https://fuyao.aicubes.cn/docs/mcp/tools/get_a_share_prices_historical_batch/) [扶摇高频动向文档](https://fuyao.aicubes.cn/docs/api-reference/high-frequency/)

BaoStock 是可选的沪深历史来源，使用其公开 Python SDK 的匿名登录和原始价分钟 K 线接口。此适配器只查询沪深股票。当前 VPS 匿名登录曾出现 `10002007` 网络接收错误，之后成功读取 `600000.SH` 和 `000001.SZ` 在 2026-12-18 的各 48 根原生 5 分钟线和各 4 根原生 60 分钟线。公开证券目录查询北交所样本方大新材返回空结果，北交所分钟数据仍未验证。米筐 RQData 是另一种受权方案，官方说明提供历史及实时 A 股分钟线，需确认北交所覆盖及账号权限。 [BaoStock SDK](https://pypi.org/project/baostock/) [BaoStock 沪深股票代码](https://www.baostock.com/mainContent?file=stockBasic.md) [RQData 文档](https://www.ricequant.com/doc/rqdata/python/)

## 小样本验证

凭据通过环境注入。探测只使用配置的接口和账号权限。

```sh
python3 -m ati.data.minute_refresh refresh --symbols 600000.SH,000001.SZ,920163.BJ
python3 -m ati.data.minute_refresh backfill --provider tushare --start 2026-12-17 --end 2026-12-18 --minutes 60 --symbols 600000.SH,000001.SZ,920163.BJ
python3 -m ati.data.minute_refresh backfill --provider baostock --start 2026-12-17 --end 2026-12-18 --minutes 60 --symbols 600000.SH,000001.SZ
```

BaoStock 命令需在隔离的 Python 环境安装 `baostock`。实时探测要在沪深京交易日的采集窗口执行。核对结果中的沪、深、京请求数和有效数，以及具体 K 线结束时间。命令默认从 ATI 的有效证券主表选择标的。相同代码和分钟窗口已入库后，实时刷新只请求剩余标的。历史回补使用相同日期、周期与标的，收到 `resume_after` 时追加 `--start-after` 续跑，并按 `failures` 单独重试实际失败的标的。历史请求一次限一个标的和至多 61 个日历日。

## 实时服务与保留

`scripts/systemd/ati-minute.service` 和 `ati-minute.timer` 是可独立安装的样例。安装前将服务中的 `User`、`Group`、`WorkingDirectory` 和 Python 路径指向 ATI 专用账户与代码目录。在仅该服务账户及管理员可读的 `/etc/ati/minute.env` 中配置 `TUSHARE_TOKEN` 和 `ATI_DATABASE_URL`。令牌不可用时保持定时器停用。

实时服务只请求尾盘需要的 5/15 分钟窗口和每天四根 60 分钟线。读取和写入保留真实接收时间。14:50 当轮只能读取 14:50 截点已收到的记录，刚闭合的 K 线可能到达较晚。历史回补记录本次接收时间，因此可供之后的运行使用；过去截点的回放仍只有当时可取得的数据。

默认单次实时刷新最多 24 次请求、单次响应最多 2 MB、每批最多 800 只、网络请求预算 35 秒。数据库所在分区剩余空间低于 `ATI_MINUTE_MIN_FREE_MIB` 时暂停采集，默认 512 MiB。共享 40 GB VPS 可设为 3072 MiB。样例服务分批清理本采集器的 5/15 分钟数据至最近 10 个日历日，60 分钟数据至最近 60 个日历日。需要长期复盘时保留单独的授权归档或备份，超过保留期的采集记录会被清理。剩余空间低于采集阈值时，仍可分批清理本采集器的过期记录，清理需要至少 256 MiB 预留空间供 SQLite 日志使用。清理释放的 SQLite 页供后续写入使用，数据库文件大小可能保持不变。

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
