"""Collect cutoff-visible equity state from an authorized XtQuant quote gateway."""
from argparse import ArgumentParser
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
from math import isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
import hashlib
import json
import re
import sqlite3

from ..adapters.fuyao import RawBatch
from ..config import load_settings
from ..db.store import Store
from .asof import SHANGHAI, timestamp
from .xt_market import XtGatewayError, connect_xtdata

SOURCE = "xtquant_equity"
SECTOR = "沪深京A股"
EQUITY = re.compile(r"[0-9]{6}\.(SH|SZ|BJ)")
EXCHANGES = ("SH", "SZ", "BJ")
FRESHNESS = timedelta(seconds=90)
LIMIT_CHUNK = 128
LIMIT_BUDGET_SECONDS = 480
PHASES = {
    1: "SUSPENDED", 11: "NOT_CONTINUOUS", 12: "NOT_CONTINUOUS", 13: "TRADING",
    14: "NOT_CONTINUOUS", 15: "NOT_CONTINUOUS", 16: "NOT_CONTINUOUS",
    17: "SUSPENDED", 18: "NOT_CONTINUOUS", 19: "NOT_CONTINUOUS", 20: "SUSPENDED",
    22: "NOT_CONTINUOUS", 23: "NOT_CONTINUOUS",
}
TICK_FIELDS = ("time", "openInt", "openInterest", "stockStatus")
DETAIL_FIELDS = ("ExchangeID", "InstrumentID", "TradingDay", "UpStopPrice", "DownStopPrice")


def _now():
    return datetime.now(timezone.utc)


def _projection(value, keys):
    if not isinstance(value, Mapping):
        return {}
    return {key: value[key] for key in keys if key in value
            and (type(value[key]) in (str, int, bool) or type(value[key]) is float and isfinite(value[key]))}


def _phase(value):
    return int(value) if type(value) in (int, float) and isfinite(value) and value in PHASES else None


def parse_state(row, receipt):
    """Use the documented equity phase field, allowing its documented openInterest alias."""
    # Calling stockStatus a status field is not a documented mapping to openInt codes.
    # If it carries a recognizable conflicting phase, treat the response as ambiguous.
    primary = [row[key] for key in ("openInt", "openInterest") if key in row]
    phases = {_phase(value) for value in primary}
    if len(phases) != 1 or None in phases:
        return None
    phase = phases.pop()
    alternate = _phase(row.get("stockStatus"))
    if alternate is not None and alternate != phase:
        return None
    value = row.get("time")
    if type(value) is not int or not 10**12 <= value < 10**13:
        return None
    event = datetime.fromtimestamp(value / 1000, timezone.utc)
    local = event.astimezone(SHANGHAI)
    if local.date() != receipt.astimezone(SHANGHAI).date() or not timedelta(0) <= receipt - event <= FRESHNESS:
        return None
    state = PHASES[phase]
    if state == "TRADING" and not (time(9, 30) <= local.time() < time(11, 30)
                                   or time(13) <= local.time() < time(14, 57)):
        return None
    return event, phase, state


def parse_limits(code, row, receipt):
    """Only accept the complete pair for the exact listed security and explicit trade day."""
    if (row.get("InstrumentID") != code[:-3] or row.get("ExchangeID") != code[-2:]
            or str(row.get("TradingDay")) != receipt.astimezone(SHANGHAI).strftime("%Y%m%d")):
        return None
    up, down = row.get("UpStopPrice"), row.get("DownStopPrice")
    # Reject known max-price/sentinel representations; the adapter makes no no-limit assertion.
    if all(type(value) in (int, float) and isfinite(value) for value in (up, down)) and 0 < down < up < 99999:
        return up, down
    return None


def _archive(store, raw_dir, operation, requested, received, raw, rows, diagnostics):
    if not rows:
        return
    accepted = {code: raw[code] for code, _, _ in rows}
    content = json.dumps({"operation": operation, "requested_at": requested.isoformat(),
                          "received_at": received.isoformat(), "rows": accepted},
                         sort_keys=True, allow_nan=False, ensure_ascii=False).encode()
    digest = hashlib.sha256(content).hexdigest()
    trade_date = received.astimezone(SHANGHAI).date().isoformat()
    path = Path(raw_dir).resolve() / SOURCE / trade_date / (digest + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temp = Path(handle.name)
            try:
                handle.write(content)
                handle.close()
                temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)
    latest_event = max(row[1][0] for row in rows) if operation == "get_full_tick" else None
    batch = RawBatch("xt-equity-" + digest, SOURCE, operation, None, requested, received,
                     diagnostics["status"], digest, str(path), len(rows), latest_event)

    def write():
        batch_id = store.insert_source_batch(batch, diagnostics)
        if operation == "get_full_tick":
            store.conn.executemany("""
                INSERT INTO picker_xt_equity_state VALUES (?,?,?,?,?,?,?) ON CONFLICT DO NOTHING
            """, ((trade_date, code, event.isoformat(), receipt.isoformat(), phase, state, batch_id)
                  for code, (event, phase, state), receipt in rows))
        else:
            store.conn.executemany("""
                INSERT INTO picker_xt_equity_limit VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING
            """, ((trade_date, code, receipt.isoformat(), up, down, batch_id)
                  for code, (up, down), receipt in rows))

    store.write(write)


def _stock_codes(conn, cutoff, codes):
    from .snapshot import _identities
    identities = _identities(conn, timestamp(cutoff))
    if codes and any(not EQUITY.fullmatch(code) for code in codes):
        raise ValueError("Expected qualified six-digit equity codes")
    requested = sorted(set(codes) if codes else identities)
    identified = {code for code in requested if EQUITY.fullmatch(code)
                  and identities.get(code, {}).get("exchange") == code[-2:]}
    return (requested if codes else sorted(identified)), identified


def _request(gateway, requested_codes, limits, clock, deadline):
    rows, raw, failure = [], {}, None
    if not limits:
        ticks = gateway.get_full_tick(requested_codes) if requested_codes else {}
        receipt = clock()
        if not isinstance(ticks, Mapping):
            raise XtGatewayError("XT_TICK_RESPONSE_INVALID")
        for code in requested_codes:
            row = raw[code] = _projection(ticks.get(code), TICK_FIELDS)
            if state := parse_state(row, receipt):
                rows.append((code, state, receipt))
    else:
        for code in requested_codes:
            if monotonic() >= deadline:
                failure = "XT_LIMIT_DEADLINE_REACHED"
                break
            try:
                detail = gateway.get_instrument_detail(code, iscomplete=True)
            except Exception:
                failure = "XT_DETAIL_REQUEST_FAILED"
                break
            receipt = clock()
            row = raw[code] = _projection(detail, DETAIL_FIELDS)
            if band := parse_limits(code, row, receipt):
                rows.append((code, band, receipt))
    return rows, raw, failure


def collect(conn, gateway, *, codes=None, limits=False, probe=False, store=None, raw_dir=None, clock=_now):
    now = lambda: timestamp(clock())
    requested = now()
    day = requested.astimezone(SHANGHAI).date().isoformat()
    if not probe:
        calendar = conn.execute("""
            SELECT c.is_trading_day FROM trading_calendar c
            LEFT JOIN source_batch b ON b.batch_id=c.source_batch_id
            WHERE c.trade_date=? AND (c.source_batch_id IS NULL OR
                (b.status='SUCCESS' AND julianday(b.received_at)<=julianday(?)))
        """, (day, requested.isoformat())).fetchone()
        if calendar is None:
            return {"status": "FAILED", "reason": "TRADING_DAY_UNVERIFIED"}
        if not calendar[0]:
            return {"status": "SKIPPED", "reason": "NON_TRADING_DAY"}
    expected, identified = _stock_codes(conn, requested, codes)
    members = gateway.get_stock_list_in_sector(SECTOR)
    if not isinstance(members, (list, tuple)):
        raise XtGatewayError("XT_EQUITY_SECTOR_RESPONSE_INVALID")
    listed = {code for code in members if isinstance(code, str) and EQUITY.fullmatch(code)}
    listed.intersection_update(identified)
    requested_codes = [code for code in expected if code in listed]
    if limits and not probe:
        known, _ = _load_limits(conn, timestamp(requested))
        requested_codes = [code for code in requested_codes if code not in known]
    else:
        known = {}
    operation = "get_instrument_detail" if limits else "get_full_tick"
    size = LIMIT_CHUNK if limits else max(1, len(requested_codes))
    deadline = monotonic() + LIMIT_BUDGET_SECONDS
    available = listed & known.keys()
    checked = set()
    failure = None
    for offset in range(0, len(requested_codes), size):
        chunk = requested_codes[offset:offset + size]
        chunk_requested = now()
        rows, raw, failure = _request(gateway, chunk, limits, now, deadline)
        received = now()
        if received.astimezone(SHANGHAI).date().isoformat() != day:
            failure = "XT_CAPTURE_CROSSED_TRADE_DATE"
            break
        available.update(code for code, _, _ in rows)
        checked.update(code for code, value in raw.items() if value)
        if not probe:
            _archive(store, raw_dir, operation, chunk_requested, received, raw, rows, {
                "status": "SUCCESS" if len(rows) == len(chunk) else "PARTIAL",
                "requested": len(chunk), "valid": len(rows),
            })
        if failure:
            break
    usable = available & set(expected)
    checked = {code for code, value in raw.items() if value}
    coverage = {
        exchange: {"expected": sum(code.endswith(exchange) for code in expected),
                   "provider_equities": sum(code.endswith(exchange) for code in expected if code in listed),
                   "returned": sum(code.endswith(exchange) for code in checked),
                   "usable": sum(code.endswith(exchange) for code in expected if code in available)}
        for exchange in EXCHANGES
    }
    diagnostics = {
        "status": "SUCCESS" if expected and len(usable) == len(expected)
        else "PARTIAL" if usable else "FAILED" if failure else "UNAVAILABLE",
        "operation": operation,
        "scope": "SYMBOLS" if codes else "ATI_LISTED_EQUITIES",
        "by_exchange": coverage, "trade_date": day, "probe": probe,
    }
    if failure:
        diagnostics["reason"] = failure
    return diagnostics


def _load_limits(conn, cutoff):
    cutoff_str = cutoff.isoformat()
    day = cutoff.astimezone(SHANGHAI).date().isoformat()
    rows = conn.execute("""
        SELECT x.*, x.received_at AS event_time FROM picker_xt_equity_limit x
        JOIN source_batch b ON b.batch_id=x.source_batch_id
        WHERE x.trade_date=? AND x.received_at<=? AND b.received_at<=? ORDER BY x.received_at
    """, (day, cutoff_str, cutoff_str))
    result = {row["security_id"]: dict(row) for row in rows}
    return result, {row["source_batch_id"] for row in result.values()}


def load_equity_evidence(conn, cutoff):
    cutoff_str = cutoff.isoformat()
    day = cutoff.astimezone(SHANGHAI).date().isoformat()
    rows = conn.execute("""
        SELECT x.* FROM picker_xt_equity_state x JOIN source_batch b ON b.batch_id=x.source_batch_id
        WHERE x.trade_date=? AND x.event_time BETWEEN ? AND ? AND x.received_at<=? AND b.received_at<=?
        ORDER BY x.event_time, x.received_at
    """, (day, (cutoff - FRESHNESS).isoformat(), cutoff_str, cutoff_str, cutoff_str))
    latest = {}
    for row in rows:
        sid, event_time, status = row["security_id"], row["event_time"], row["trade_status"]
        previous = latest.get(sid)
        if previous is None or event_time != previous[0]:
            latest[sid] = (event_time, {status}, dict(row))
        else:
            previous[1].add(status)
    states = {sid: row for sid, (_, statuses, row) in latest.items() if len(statuses) == 1}
    bands, sources = _load_limits(conn, cutoff)
    return states, bands, sources | {row["source_batch_id"] for row in states.values()}


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--limits-only", action="store_true")
    parser.add_argument("--codes", help="Comma-separated .SH, .SZ or .BJ equity codes")
    args = parser.parse_args(argv)
    codes = [code.strip().upper() for code in args.codes.split(",")] if args.codes else None
    settings = load_settings()
    try:
        gateway = connect_xtdata()
        if args.probe:
            path = Path(settings.database_url.removeprefix("sqlite:///")).resolve()
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                result = collect(conn, gateway, codes=codes, limits=args.limits_only, probe=True)
        else:
            with closing(Store(settings.database_url)) as store:
                store.migrate()
                result = collect(store.conn, gateway, codes=codes, limits=args.limits_only,
                                 store=store, raw_dir=settings.raw_data_dir)
    except XtGatewayError as exc:
        result = {"status": "FAILED", "reason": str(exc)}
    except (OSError, sqlite3.Error, ValueError):
        result = {"status": "FAILED", "reason": "XT_CAPTURE_INPUT_OR_STORE_ERROR"}
    except Exception:
        result = {"status": "FAILED", "reason": "XT_DATA_REQUEST_FAILED"}
    print(json.dumps(result, ensure_ascii=False))
    return {"SUCCESS": 0, "SKIPPED": 0, "PARTIAL": 3, "UNAVAILABLE": 4}.get(result["status"], 1)


if __name__ == "__main__":
    raise SystemExit(main())
