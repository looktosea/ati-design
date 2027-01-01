"""Compare authorized XtQuant 5m responses with independent ATI history without writing."""
from argparse import ArgumentParser
from contextlib import closing
from datetime import date, datetime, timezone
import json
from math import isclose
from pathlib import Path
import sqlite3

from ..config import load_settings
from .asof import SHANGHAI, complete_bars, timestamp
from .baostock_history import MinuteProviderError, SOURCE as BAOSTOCK_SOURCE
from .minute_refresh import _bar_end, _normalize
from .xt_market import XtGatewayError, connect_xtdata
from .xt_minutes import FRAME, SOURCE, MarketContract, configured_gateway, read_native, session_ends

OHLC = ("open", "high", "low", "close")
MEASURES = (*OHLC, "volume_shares", "turnover_cny")


def _match(left, right):
    return all(isclose(left[key], right[key], rel_tol=0,
                       abs_tol=0 if key == "volume_shares" else .01 if key == "turnover_cny" else .000001)
               for key in MEASURES)


def _references(conn, sid, day, receipt):
    ends = session_ends(day)
    if sid.endswith(".BJ"):
        row = conn.execute("""
            SELECT d.*, b.source_name FROM picker_daily_observation d JOIN source_batch b ON b.batch_id=d.source_batch_id
            WHERE d.kind='STOCK' AND d.security_id=? AND d.trade_date=?
              AND b.status='SUCCESS' AND b.source_name='fuyao'
              AND b.endpoint='/api/a-share/prices/historical-batch' AND d.received_at BETWEEN ? AND ?
              AND julianday(b.received_at) <= julianday(d.received_at)
            ORDER BY d.received_at DESC LIMIT 1
        """, (sid, day.isoformat(), timestamp(ends[-1]).isoformat(), timestamp(receipt).isoformat())).fetchone()
        if row and row["volume_shares"] and row["turnover_cny"]:
            return {ends[-1]: dict(row)}, row["source_name"] + "#" + row["source_batch_id"]
        return {}, None
    refs = {}
    for row in conn.execute("""
        SELECT payload_json FROM picker_bar
        WHERE security_id=? AND source=? AND timeframe='5m' AND price_basis='RAW' AND is_complete=1
          AND bar_end BETWEEN ? AND ? AND received_at<=? ORDER BY received_at
    """, (sid, BAOSTOCK_SOURCE, timestamp(ends[0]).isoformat(), timestamp(ends[-1]).isoformat(),
          timestamp(receipt).isoformat())):
        bar = json.loads(row["payload_json"])
        if complete_bars([bar], receipt) and bar["volume_shares"] > 0 and bar["turnover_cny"] > 0:
            refs[timestamp(bar["bar_end"])] = bar
    return refs, BAOSTOCK_SOURCE


def _candidate(sid, day, series, receipt, contract):
    accepted = {}
    for label, native in series.items():
        if label.date() != day:
            continue
        try:
            row = contract.row(sid, label, native)
            row["source_contract"] = contract.evidence
            end = _bar_end(row)
            accepted[end] = _normalize(row, 5, end, receipt, SOURCE)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return accepted


def _daily(rows, ends):
    return {"open": rows[ends[0]]["open"], "close": rows[ends[-1]]["close"],
            "high": max(bar["high"] for bar in rows.values()),
            "low": min(bar["low"] for bar in rows.values()),
            **{key: sum(bar[key] for bar in rows.values()) for key in MEASURES[-2:]}}


def calibrate(conn, series, day, receipt, gateway):
    markets = {}
    details = {}
    ends = session_ends(day)
    for sid, native in series.items():
        market = sid[-2:]
        references, provenance = _references(conn, sid, day, receipt)
        matches = []
        for label in ("start", "end"):
            for unit in ("shares", "lots100"):
                contract = MarketContract(label, unit, "CNY", f"{provenance}/{sid}/{day}")
                rows = _candidate(sid, day, native, receipt, contract)
                if market == "BJ":
                    consistent = references and rows.keys() == set(ends) and _match(_daily(rows, ends), references[ends[-1]])
                    compared = len(ends)
                else:
                    offset = FRAME if label == "start" else FRAME * 0
                    overlap = {native_label + offset for native_label in native} & references.keys()
                    consistent = (len(overlap) >= 2 and overlap <= rows.keys()
                                  and all(_match(rows[end], references[end]) for end in overlap))
                    compared = len(overlap)
                if consistent:
                    matches.append((contract, compared))
        details[sid] = {"native_rows": len(native), "reference_bars": len(references), "matching_mappings": len(matches)}
        if len(matches) == 1:
            contract, compared = matches[0]
            details[sid]["matched_intervals"] = compared
            markets[market] = vars(contract)
    return {"status": "SUCCESS" if len(markets) == 3 else "PARTIAL" if markets else "BLOCKED",
            "received_at": timestamp(receipt).isoformat(), "samples": details,
            "contract": {"version": 1, "source": SOURCE, "gateway": gateway, "markets": markets}}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    parser.add_argument("--symbols", default="600000.SH,000001.SZ,920163.BJ")
    args = parser.parse_args()
    symbols = args.symbols.split(",")
    if len(symbols) != 3 or {sid[-2:] for sid in symbols} != {"SH", "SZ", "BJ"} or any(
        len(sid) != 9 or sid[6] != "." or not sid[:6].isascii() or not sid[:6].isdigit() for sid in symbols
    ):
        parser.error("--symbols requires one qualified equity per SH, SZ and BJ")
    database = load_settings().database_url
    if not database.startswith("sqlite:///"):
        parser.error("ATI SQLite database is required")
    gateway = configured_gateway()
    try:
        with closing(sqlite3.connect(Path(database[10:]).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            xtdata = connect_xtdata(**gateway)
            series, receipt = read_native(xtdata, symbols, count=49, clock=lambda: datetime.now(timezone.utc))
            result = calibrate(conn, series, args.date, receipt,
                               {"host": gateway["host"], "port": int(gateway["port"])})
    except (MinuteProviderError, XtGatewayError, sqlite3.Error) as exc:
        print(json.dumps({"status": "BLOCKED", "reason": str(exc) if not isinstance(exc, sqlite3.Error)
                          else "XT_MINUTE_REFERENCE_DATABASE_UNAVAILABLE"}))
        return 1
    print(json.dumps(result))
    return int(result["status"] != "SUCCESS")


if __name__ == "__main__":
    raise SystemExit(main())
