# 迅投 XtQuant 逐股状态

ATI 连接运营方指定并获准使用的独立行情网关。Linux 需安装迅投授权的投研专业版或更高级别、配套的 Linux 原生 SDK 和 Python 版本。系统服务示例使用 ATI 私有的 `/opt/ati/.venv-xt/bin/python`。网关和授权应由运营方独立配置。 [迅投 Linux 指南](https://dict.thinktrader.net/nativeApi/Linux版xtquant快速开始指南.html)

将网关地址写入 `/etc/ati/xtquant.env`，填写运营方实际分配的私网 IPv4 地址和端口，支持本机回环、RFC 1918 和 Tailscale 网段。SDK 断线时仍使用同一地址。

```dotenv
ATI_XTQUANT_HOST=127.0.0.1
ATI_XTQUANT_PORT=58610
```

使用已加载 ATI 配置和网关变量的环境，在交易时段先执行无写入的三市场样本检查，再核对全市场覆盖。状态和日参考限价分别检查。

```shell
/opt/ati/.venv-xt/bin/python -m ati.data.xt_equity --probe --codes 600000.SH,000001.SZ,920002.BJ
/opt/ati/.venv-xt/bin/python -m ati.data.xt_equity --probe --limits-only --codes 600000.SH,000001.SZ,920002.BJ
/opt/ati/.venv-xt/bin/python -m ati.data.xt_equity --probe
```

检查报告分别统计 ATI 在市股票预期数、提供商沪深京 A 股板块确认数、状态或限价回包数和有效证据数。配置缺失、SDK 缺失或连接失败会给出独立失败代码；成功连通但只有部分或没有有效记录时分别返回 3 或 4。全量日限价依证券查询，建议先确认供应商配额、网关容量和实际盘前到达时间。只有授权和实盘覆盖已核实的服务才启用。示例定时器分别为 `ati-xt-equity.timer` 和 `ati-xt-equity-limits.timer`。

状态来自逐股 `get_full_tick` 的毫秒交易事件时戳及股票专用 `openInt` 或文档注明的 `openInterest` 表示。状态码 13 仅在连续竞价时段记录为 TRADING，1、17、20 为停牌，其余有明确定义的非连续竞价阶段单独保存。快照仅使用截止时点已接收且事件距截止不超过 90 秒的证据，交易所确认仍有效的停牌优先。数值未知、字段冲突、旧缓存和非股票的记录保留缺口。 [股票行情接口](https://dict.thinktrader.net/dictionary/stock.html) [股票状态枚举](https://dict.thinktrader.net/innerApi/data_structure.html)

日限价仅采纳 `get_instrument_detail` 对同一市场、代码和明确 `TradingDay` 提供的完整双侧价格。限价观测以原始响应的实际接收时间进入快照，北交所正式日参考和带时戳且合格的行情修订保留优先级。缺少配对或出现哨兵时保留缺口。这两项接口未证实提供全范围风险审核结果，沿用独立风险证据。 [XtData 官方接口](https://dict.thinktrader.net/nativeApi/xtdata.html) [SDK 版本记录](https://dict.thinktrader.net/nativeApi/download_xtquant.html)
