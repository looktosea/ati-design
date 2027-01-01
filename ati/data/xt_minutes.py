"""Native 5-minute bars from a dedicated XtQuant gateway with verified market contracts."""
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
import json
import math
import os
from pathlib import Path
from functools import lru_cache

from .asof import SHANGHAI
from .ingest import _ohlc
from .baostock_history import MinuteProviderError
from .xt_market import XtGatewayError, connect_xtdata

SOURCE = "xtquant:get_full_kline"
FIELDS = ("time", "open", "high", "low", "close", "volume", "amount")
MARKETS = {"SH", "SZ", "BJ"}
FRAME = timedelta(minutes=5)


@dataclass(frozen=True)
class MarketContract:
    timestamp_label: str
    volume_unit: str
    amount_unit: str
    evidence: str

    def __post_init__(self):
        if (self.timestamp_label not in {"start", "end"} or self.volume_unit not in {"shares", "lots100"}
                or self.amount_unit != "CNY" or not isinstance(self.evidence, str) or not self.evidence.strip()):
            raise ValueError("invalid market contract")

    def row(self, sid, label, native):
        end = label + FRAME if self.timestamp_label == "start" else label
        if end not in session_ends(end.date()):
            raise ValueError("unaligned interval")
        return {"ts_code": sid, "time": end.strftime("%Y-%m-%d %H:%M:%S"),
                "open": native["open"], "high": native["high"], "low": native["low"], "close": native["close"],
                "vol": native["volume"] * (100 if self.volume_unit == "lots100" else 1),
                "amount": native["amount"]}


@lru_cache(maxsize=8)
def session_ends(day):
    return tuple(datetime.combine(day, start, SHANGHAI) + index * FRAME
            for start in (time(9, 30), time(13)) for index in range(1, 25))


def configured_gateway():
    return {"host": os.environ.get("ATI_XTQUANT_HOST"), "port": os.environ.get("ATI_XTQUANT_PORT")}


def load_contract(path, gateway):
    if not path:
        raise MinuteProviderError("XT_MINUTE_CONTRACT_MISSING")
    try:
        with Path(path).open(encoding="utf-8") as stream:
            payload = json.loads(stream.read(16_385))
        if not gateway["host"] or not gateway["port"]:
            raise MinuteProviderError("XT_GATEWAY_NOT_CONFIGURED")
        expected = {"host": gateway["host"], "port": int(gateway["port"])}
        if payload["source"] != SOURCE or payload["version"] != 1 or payload["gateway"] != expected:
            raise ValueError
        contracts = {market: MarketContract(**spec) for market, spec in payload["markets"].items()}
        if not contracts or contracts.keys() - MARKETS:
            raise ValueError
        return contracts
    except (OSError, AttributeError, KeyError, TypeError, ValueError):
        raise MinuteProviderError("XT_MINUTE_CONTRACT_INVALID") from None


def read_native(xtdata, symbols, *, count, clock):
    """Read genuine SDK bars. Each field is indexed by symbol then by native time column."""
    try:
        frames = xtdata.get_full_kline(field_list=list(FIELDS), stock_list=list(symbols),
                                      period="5m", count=count, dividend_type="none", fill_data=False)
    except Exception:
        raise MinuteProviderError("XT_MINUTE_READ_FAILED") from None
    receipt = clock()
    if not isinstance(frames, dict) or not set(FIELDS) <= frames.keys():
        raise MinuteProviderError("XT_MINUTE_INVALID_RESPONSE")
    rows = {}
    for sid in symbols:
        try:
            fields = {name: frames[name].loc[sid].to_dict() for name in FIELDS}
        except (AttributeError, KeyError, TypeError):
            continue
        series = {}
        conflicting = set()
        for column, raw in fields["time"].items():
            try:
                if not math.isfinite(raw) or raw != int(raw) or not 10**12 <= raw < 10**13:
                    continue
                label = datetime.fromtimestamp(int(raw) / 1000, SHANGHAI)
                if label.second or label.microsecond or label > receipt + FRAME:
                    continue
            except (TypeError, ValueError, OSError, OverflowError):
                continue
            try:
                values = {name: float(fields[name][column]) for name in FIELDS[1:]}
            except (TypeError, ValueError, KeyError, OverflowError):
                values = {}
            if label in series and series[label] != values:
                conflicting.add(label)
            series[label] = values
        rows[sid] = {label: values if label not in conflicting else {} for label, values in series.items()}
    return rows, receipt


class XtMinuteClient:
    live_source = SOURCE
    live_frames = (5,)

    def __init__(self, contracts, gateway, *, connect=connect_xtdata, clock=None):
        self.contracts = contracts
        self.live_markets = frozenset(contracts)
        self.gateway = gateway
        self.connect = connect
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.xtdata = None

    def live_windows(self, now):
        local = now.astimezone(SHANGHAI)
        ends = session_ends(local.date())
        for end in ends[:-1]:
            retry_at = end if end.time() != time(11, 30) else end.replace(hour=13, minute=0)
            if retry_at <= local < retry_at + 2 * FRAME:
                yield 5, end

    def closed_bars(self, symbols, minutes, timeout):
        if minutes != 5:
            raise ValueError("XtQuant currently collects native 5m only")
        if self.xtdata is None:
            try:
                self.xtdata = self.connect(**self.gateway)
            except XtGatewayError as exc:
                raise MinuteProviderError(str(exc)) from None
        rows, receipt = read_native(self.xtdata, symbols, count=3, clock=self.clock)
        closed = []
        for sid, series in rows.items():
            contract = self.contracts.get(sid[-2:])
            if contract is None:
                continue
            day = receipt.astimezone(SHANGHAI).date()
            ends = session_ends(day)
            slot = {end: index for index, end in enumerate(ends)}
            for label, native in sorted(series.items()):
                end = label + FRAME if contract.timestamp_label == "start" else label
                index = slot.get(end)
                if not native or index is None or index == len(ends) - 1 or end >= receipt:
                    continue
                next_end = ends[index + 1]
                if next_end - FRAME > receipt:
                    continue
                next_label = next_end - FRAME if contract.timestamp_label == "start" else next_end
                successor = series.get(next_label)
                if not successor or not _ohlc(successor) or not all(
                    math.isfinite(successor[key]) and successor[key] > 0 for key in ("volume", "amount")
                ):
                    continue
                closed.append(dict(contract.row(sid, label, native), source_contract=contract.evidence))
        return closed, receipt
