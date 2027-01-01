"""Capture the fixed CSI All Share benchmark from an authorized XtQuant gateway."""
from __future__ import annotations

import argparse
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
from sys import float_info
from tempfile import NamedTemporaryFile

from ..adapters.fuyao import RawBatch
from ..config import load_settings
from ..db.store import Store
from .asof import SHANGHAI
from .intraday_collector import DEFAULT_BENCHMARK
from .xt_market import XtGatewayError, connect_xtdata

SYMBOL = "000985.SH"
NAME = "中证全指"
SOURCE = "xtquant:get_full_tick"
MAX_AGE = timedelta(seconds=60)


class BenchmarkQuoteError(ValueError):
    """A safe, structured data rejection."""


def _session(moment):
    clock = moment.astimezone(SHANGHAI).time()
    return time(9, 30) <= clock <= time(11, 30) or time(13) <= clock <= time(15)


def _identity(provider):
    types = provider.get_instrument_type(SYMBOL)
    detail = provider.get_instrument_detail(SYMBOL)
    name = detail.get("InstrumentName") if isinstance(detail, dict) else None
    if (not isinstance(types, dict) or types.get("index") is not True
            or any(types.get(key) for key in ("stock", "fund", "etf"))
            or not isinstance(detail, dict) or detail.get("ExchangeID") != "SH"
            or detail.get("InstrumentID") != "000985"
            or not isinstance(name, str) or name.strip() not in {NAME, NAME + "指数"}):
        raise BenchmarkQuoteError("BENCHMARK_IDENTITY_UNVERIFIED")
    return {key: detail[key] for key in ("ExchangeID", "InstrumentID", "InstrumentName")}


def _price(raw, key):
    value = raw.get(key)
    if type(value) not in (int, float) or not isfinite(value) or not 0 < value < float_info.max:
        raise BenchmarkQuoteError("BENCHMARK_PRICE_UNVERIFIED")
    return value


def parse_quote(ticks, received_at):
    """Require the native XtQuant Unix millisecond timestamp, including the session date."""
    raw = ticks.get(SYMBOL) if isinstance(ticks, dict) else None
    if not isinstance(raw, dict) or not raw:
        raise BenchmarkQuoteError("BENCHMARK_TICK_UNAVAILABLE")
    stamp = raw.get("time")
    if type(stamp) is not int or not 1_000_000_000_000 <= stamp < 10_000_000_000_000:
        raise BenchmarkQuoteError("BENCHMARK_EVENT_TIME_UNVERIFIED")
    seconds, milliseconds = divmod(stamp, 1000)
    event = datetime.fromtimestamp(seconds, timezone.utc) + timedelta(milliseconds=milliseconds)
    if event > received_at:
        raise BenchmarkQuoteError("BENCHMARK_TICK_FROM_FUTURE")
    if (event.astimezone(SHANGHAI).date() != received_at.astimezone(SHANGHAI).date()
            or received_at - event > MAX_AGE):
        raise BenchmarkQuoteError("BENCHMARK_TICK_STALE")
    if not _session(event) or not _session(received_at):
        raise BenchmarkQuoteError("OUTSIDE_MARKET_SESSION")
    return {
        "kind": "INDEX", "security_id": DEFAULT_BENCHMARK, "source": SOURCE,
        "event_time": event.isoformat(), "received_at": received_at.isoformat(),
        "decision_cutoff": received_at.isoformat(), "last_price": _price(raw, "lastPrice"),
        "prev_close": _price(raw, "lastClose"),
    }


def _get_quote(provider, clock):
    identity = _identity(provider)
    requested = clock().astimezone(timezone.utc)
    ticks = provider.get_full_tick([SYMBOL])
    received = clock().astimezone(timezone.utc)
    quote = parse_quote(ticks, received)
    native = {key: ticks[SYMBOL][key] for key in ("time", "lastPrice", "lastClose")}
    return quote, identity, native, requested, received


def preflight(provider=None, *, clock=lambda: datetime.now(timezone.utc)):
    """Read and validate the gateway's current quote without opening the ATI database."""
    try:
        if provider is None:
            provider = connect_xtdata()
        quote, *_ = _get_quote(provider, clock)
    except (BenchmarkQuoteError, XtGatewayError) as exc:
        return {"status": "BLOCKED", "reason": str(exc), "security_id": DEFAULT_BENCHMARK}
    except Exception:
        return {"status": "BLOCKED", "reason": "XTQUANT_GATEWAY_OR_ENTITLEMENT_UNAVAILABLE",
                "security_id": DEFAULT_BENCHMARK}
    return {"status": "READY", **quote}


def _check_calendar(conn, moment):
    day = moment.astimezone(SHANGHAI).date()
    row = conn.execute("""
        SELECT calendar.is_trading_day
        FROM trading_calendar calendar
        LEFT JOIN source_batch batch ON batch.batch_id=calendar.source_batch_id
        WHERE calendar.trade_date=? AND
              (calendar.source_batch_id IS NULL OR
               (batch.status='SUCCESS' AND julianday(batch.received_at)<=julianday(?)))
    """, (day.isoformat(), moment.isoformat())).fetchone()
    if row is None:
        return "TRADING_CALENDAR_UNVERIFIED"
    return None if row[0] == 1 else "NON_TRADING_DAY"


def _write_quote(settings, store, quote, identity, native, requested, received):
    archive = json.dumps({"instrument": identity, "full_tick_fields": native},
                         ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()
    digest = sha256(archive).hexdigest()
    event = datetime.fromisoformat(quote["event_time"])
    path = (Path(settings.raw_data_dir).resolve() / "xtquant-benchmark" /
            event.astimezone(SHANGHAI).date().isoformat() / f"{digest}.json")

    def write():
        previous = store.conn.execute("""
            SELECT payload_json FROM picker_quote WHERE security_id=? AND event_time=? AND source=?
            ORDER BY received_at DESC LIMIT 1
        """, (quote["security_id"], quote["event_time"], SOURCE)).fetchone()
        if previous:
            old = json.loads(previous[0])
            if any(old.get(key) != quote[key] for key in ("last_price", "prev_close")):
                raise BenchmarkQuoteError("BENCHMARK_CONFLICTING_NATIVE_TICK")
            return "UNCHANGED", old
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            temporary = None
            try:
                with NamedTemporaryFile(dir=path.parent, delete=False) as file:
                    temporary = Path(file.name)
                    file.write(archive)
                    file.flush()
                    os.fsync(file.fileno())
                temporary.replace(path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        batch = RawBatch(f"xtquant-benchmark-{digest}", SOURCE, "get_full_tick", None,
                         requested, received, "SUCCESS", digest, str(path), 1, event)
        data = {**quote, "source_batch_id": store.insert_source_batch(batch, {"instrument": SYMBOL})}
        store.conn.execute("INSERT INTO picker_quote VALUES (?,?,?,?,?)",
                           (data["security_id"], data["event_time"], data["received_at"], SOURCE,
                            json.dumps(data, ensure_ascii=False, allow_nan=False)))
        return "SUCCESS", data

    return store.write(write)


def capture_benchmark(settings, store, provider=None, *, clock=lambda: datetime.now(timezone.utc)):
    now = clock().astimezone(timezone.utc)
    calendar_reason = _check_calendar(store.conn, now)
    if calendar_reason:
        status = "SKIPPED" if calendar_reason == "NON_TRADING_DAY" else "BLOCKED"
        return {"status": status, "reason": calendar_reason, "security_id": DEFAULT_BENCHMARK}
    if not _session(now):
        return {"status": "SKIPPED", "reason": "OUTSIDE_MARKET_SESSION", "security_id": DEFAULT_BENCHMARK}
    try:
        if provider is None:
            provider = connect_xtdata()
        observation = _get_quote(provider, clock)
    except (BenchmarkQuoteError, XtGatewayError) as exc:
        return {"status": "BLOCKED", "reason": str(exc), "security_id": DEFAULT_BENCHMARK}
    except Exception:
        return {"status": "BLOCKED", "reason": "XTQUANT_GATEWAY_OR_ENTITLEMENT_UNAVAILABLE",
                "security_id": DEFAULT_BENCHMARK}
    if calendar_reason := _check_calendar(store.conn, observation[-1]):
        return {"status": "BLOCKED", "reason": calendar_reason, "security_id": DEFAULT_BENCHMARK}
    try:
        status, quote = _write_quote(settings, store, *observation)
    except BenchmarkQuoteError as exc:
        return {"status": "BLOCKED", "reason": str(exc), "security_id": DEFAULT_BENCHMARK}
    return {"status": status, **quote}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preflight", action="store_true", help="verify identity and fresh data without storing a quote")
    args = parser.parse_args(argv)
    if args.preflight:
        result = preflight()
    else:
        settings = load_settings()
        store = Store(settings.database_url)
        try:
            store.migrate()
            result = capture_benchmark(settings, store)
        finally:
            store.close()
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in {"READY", "SUCCESS", "UNCHANGED", "SKIPPED"} else 3


if __name__ == "__main__":
    raise SystemExit(main())
