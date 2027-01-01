"""Incrementally collect authorized Tushare closed equity bars."""
from argparse import ArgumentParser
from collections import Counter
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta, timezone
import json
from itertools import zip_longest
import os
import signal
import socket
import shutil
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from ..config import load_settings
from ..db.store import Store
from .asof import SHANGHAI, timestamp
from .baostock_history import BaoStockHistoryClient, MinuteProviderError, SOURCE as BAOSTOCK_SOURCE, baostock_session_lock
from .ingest import SECURITY_ID, _bar, _common
from .snapshot import _identities
from .xt_minutes import SOURCE as XT_SOURCE, XtMinuteClient, configured_gateway, load_contract

PROVIDER_URL = "https://api.tushare.pro"
SOURCE = "tushare:rt_min"
BAOSTOCK_ROLLUP_SOURCE = BAOSTOCK_SOURCE + ":5m_rollup"
HISTORICAL_SOURCE = "tushare:stk_mins"
FIELDS = ("ts_code", "time", "open", "high", "low", "close", "vol", "amount")
EXCHANGES = ("SH", "SZ", "BJ")
MINUTE_FRAMES = (5, 15, 60)
STOP_CODES = {"MINUTE_PROVIDER_UNAUTHORIZED", "MINUTE_PROVIDER_RATE_LIMITED", "XT_GATEWAY_NOT_CONFIGURED",
              "XT_GATEWAY_CONFIG_INVALID", "XT_SDK_UNAVAILABLE", "XT_GATEWAY_CONNECTION_FAILED",
              "XT_MINUTE_READ_FAILED", "XT_MINUTE_INVALID_RESPONSE"}
TUSHARE_MAX_SYMBOLS = 300
DEFAULT_LIVE_REQUESTS = 48
MAX_RESPONSE_BYTES = 2_000_000
DEFAULT_MINIMUM_FREE_MIB = 512
PRUNE_RESERVE_MIB = 256


class TushareMinuteClient:
    historical_source = HISTORICAL_SOURCE

    def __init__(self, token, transport=urlopen):
        if not token:
            raise ValueError("TUSHARE_TOKEN is required")
        self._token = token
        self._transport = transport

    def closed_bars(self, symbols, minutes, timeout):
        if not 1 <= len(symbols) <= TUSHARE_MAX_SYMBOLS:
            raise ValueError("Tushare rt_min supports at most 300 symbols per request")
        return self._query("rt_min", {"ts_code": ",".join(symbols), "freq": f"{minutes}MIN"},
                           FIELDS, timeout, 1000)

    def historical_bars(self, symbol, minutes, start, end, timeout):
        fields = ("ts_code", "trade_time", *FIELDS[2:])
        rows, received = self._query("stk_mins", {
            "ts_code": symbol, "freq": f"{minutes}min",
            "start_date": f"{start} 09:30:00", "end_date": f"{end} 15:00:00",
        }, fields, timeout, 8000)
        return [dict(row, time=row["trade_time"]) for row in rows], received

    def _query(self, api_name, params, expected_fields, timeout, row_limit):
        body = {"api_name": api_name, "token": self._token, "params": params,
                "fields": ",".join(expected_fields)}
        request = Request(PROVIDER_URL, data=json.dumps(body).encode(), method="POST",
                          headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            with self._transport(request, timeout=timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                received = datetime.now(timezone.utc)
        except HTTPError as exc:
            status = exc.code
            exc.close()
            if status in {401, 403}:
                code = "MINUTE_PROVIDER_UNAUTHORIZED"
            elif status == 429:
                code = "MINUTE_PROVIDER_RATE_LIMITED"
            else:
                code = "MINUTE_PROVIDER_HTTP_ERROR"
            raise MinuteProviderError(code) from None
        except (URLError, TimeoutError, OSError):
            raise MinuteProviderError("MINUTE_PROVIDER_UNAVAILABLE") from None
        try:
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError
            payload = json.loads(raw)
            if payload.get("code") == 2002:
                raise MinuteProviderError("MINUTE_PROVIDER_UNAUTHORIZED")
            if payload.get("code") != 0:
                raise MinuteProviderError("MINUTE_PROVIDER_REJECTED")
            fields = payload["data"]["fields"]
            rows = payload["data"]["items"]
            if not set(expected_fields) <= set(fields) or len(fields) != len(set(fields)) or len(rows) > row_limit:
                raise ValueError
            return [dict(zip(fields, row, strict=True)) for row in rows], received
        except (TypeError, ValueError, AttributeError, KeyError):
            raise MinuteProviderError("MINUTE_PROVIDER_INVALID_RESPONSE") from None


def minute_storage_available(store):
    reserve = int(os.environ.get("ATI_MINUTE_MIN_FREE_MIB", DEFAULT_MINIMUM_FREE_MIB))
    if not 512 <= reserve <= 65_536:
        raise ValueError("ATI_MINUTE_MIN_FREE_MIB must be between 512 and 65536")
    return shutil.disk_usage(store.path.parent).free >= reserve * 1024 * 1024


def minute_pruning_available(store):
    # The prune writes short transactions and can use a smaller reserve than
    # ingestion, while leaving room for SQLite rollback journal or WAL growth.
    return shutil.disk_usage(store.path.parent).free >= PRUNE_RESERVE_MIB * 1024 * 1024


def scheduled_windows(now):
    """Return current market-session ends relevant to tail selection and DV."""
    local = timestamp(now).astimezone(SHANGHAI)
    day = local.date()
    endings = {
        5: [time(14, minute) for minute in range(5, 51, 5)],
        15: [time(13, 45), time(14), time(14, 15), time(14, 30), time(14, 45)],
        60: [time(10, 30), time(11, 30), time(14), time(15)],
    }
    for frame, times in endings.items():
        for clock in times:
            end = datetime.combine(day, clock, SHANGHAI)
            if timedelta(0) <= local - end < timedelta(minutes=5):
                yield frame, end


def _bar_end(row):
    label = row["time"]
    if not isinstance(label, str) or len(label) != 19:
        raise ValueError("invalid provider time")
    end = datetime.fromisoformat(label)
    if end.tzinfo is not None:
        raise ValueError("provider time must be Shanghai local")
    return end.replace(tzinfo=SHANGHAI)


def _normalize(row, minutes, expected_end, receipt, source=SOURCE):
    end = _bar_end(row)
    if end != expected_end or end > receipt:
        raise ValueError("unavailable interval")
    volume, amount = row["vol"], row["amount"]
    record = {"record_type": "bar", "security_id": row["ts_code"], "source": source,
              "timeframe": f"{minutes}m", "price_basis": "RAW", "is_complete": True,
              "bar_start": (end - timedelta(minutes=minutes)).isoformat(), "bar_end": end.isoformat(),
              "event_time": end.isoformat(), "received_at": receipt.isoformat(),
              "decision_cutoff": receipt.isoformat(), "open": row["open"], "high": row["high"],
              "low": row["low"], "close": row["close"], "volume_shares": volume,
              "turnover_cny": amount}
    if source == XT_SOURCE:
        record["source_contract"] = row["source_contract"]
    result = _bar(_common(record, receipt))
    if volume != int(volume) or (volume == 0) != (amount == 0):
        raise ValueError("unexpected shares/CNY quantity")
    # A mismatched lot or amount unit is visible in turnover / shares.
    if volume and not result["low"] - 0.01 <= amount / volume <= result["high"] + 0.01:
        raise ValueError("turnover per share is outside the observed range")
    return result


def _coverage(symbols, observed):
    requested = Counter(symbol[-2:] for symbol in symbols)
    available = Counter(symbol[-2:] for symbol in observed)
    return {market: {"requested": requested[market], "available": available[market]} for market in EXCHANGES}


def _stored(conn, start, end, minutes, source=SOURCE):
    return {row[0] for row in conn.execute("""
        SELECT DISTINCT security_id FROM picker_bar
        WHERE source = ? AND timeframe = ? AND bar_start = ? AND bar_end = ? AND is_complete = 1
    """, (source, f"{minutes}m", start, end))}


def _store_batch(conn, rows):
    if not rows:
        return 0
    key_fields = ("security_id", "timeframe", "bar_start", "source", "price_basis", "received_at",
                  "bar_end", "event_time", "decision_cutoff", "is_complete")

    def insert():
        added = 0
        for row in rows:
            cursor = conn.execute("""
                INSERT INTO picker_bar (security_id,timeframe,bar_start,source,price_basis,received_at,
                    bar_end,event_time,decision_cutoff,is_complete,payload_json)
                SELECT ?,?,?,?,?,?,?,?,?,?,?
                WHERE NOT EXISTS (SELECT 1 FROM picker_bar WHERE security_id=? AND timeframe=? AND bar_start=?
                    AND source=? AND price_basis=? AND bar_end=? AND received_at <= ? AND is_complete=1)
            """, (*[row[key] for key in key_fields],
                  json.dumps(row, separators=(",", ":"), allow_nan=False),
                  *[row[key] for key in key_fields[:5]], row["bar_end"], row["received_at"]))
            added += cursor.rowcount
        return added

    if conn.in_transaction:
        return insert()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        return insert()


def _equity_symbols(store, now, symbols):
    if symbols is None:
        return sorted(sid for sid in _identities(store.conn, now)
                      if SECURITY_ID.fullmatch(sid) and sid[-2:] in EXCHANGES)
    if any(not SECURITY_ID.fullmatch(sid) or sid[-2:] not in EXCHANGES for sid in symbols):
        raise ValueError("minute refresh requires qualified SH, SZ or BJ equity symbols")
    return sorted(set(symbols))


def _market_batches(symbols, size):
    def chunks(market):
        group = [sid for sid in symbols if sid.endswith(f".{market}")]
        for offset in range(0, len(group), size):
            yield group[offset:offset + size]

    for round_of_batches in zip_longest(*(chunks(market) for market in EXCHANGES)):
        yield from (batch for batch in round_of_batches if batch)


def refresh_minutes(store, client, *, now=None, symbols=None, batch_size=TUSHARE_MAX_SYMBOLS,
                    max_requests=DEFAULT_LIVE_REQUESTS,
                    wall_seconds=35, request_timeout=5):
    """Fetch today's latest closed intervals and resume missing symbols from SQLite."""
    if not 1 <= batch_size <= TUSHARE_MAX_SYMBOLS or not 1 <= max_requests <= 100 or not 0 < wall_seconds <= 60 or not 0 < request_timeout <= 20:
        raise ValueError("invalid minute refresh resource limits")
    now = timestamp(now if now is not None else datetime.now(timezone.utc))
    source = getattr(client, "live_source", SOURCE)
    live_frames = getattr(client, "live_frames", MINUTE_FRAMES)
    live_markets = getattr(client, "live_markets", frozenset(EXCHANGES))
    window_schedule = getattr(client, "live_windows", scheduled_windows)
    windows = [(minutes, end) for minutes, end in window_schedule(now) if minutes in live_frames]
    calendar = store.conn.execute("SELECT is_trading_day FROM trading_calendar WHERE trade_date=?",
                                  (now.astimezone(SHANGHAI).date().isoformat(),)).fetchone()
    if not windows or calendar is None or not calendar[0]:
        return {"status": "SKIPPED", "reason": "NO_DUE_TRADING_WINDOW", "windows": [], "requests": 0}
    symbols = _equity_symbols(store, now, symbols)
    if not symbols:
        return {"status": "BLOCKED", "reason": "EQUITY_UNIVERSE_MISSING", "windows": [], "requests": 0}
    if not minute_storage_available(store):
        return {"status": "BLOCKED", "reason": "MINUTE_STORAGE_LOW", "windows": [], "requests": 0}
    scope = set(symbols)
    deadline = monotonic() + wall_seconds
    requests = 0
    output = []
    errors = Counter()
    stop = False
    for minutes, end in windows:
        end_iso = timestamp(end).isoformat()
        start_iso = timestamp(end - timedelta(minutes=minutes)).isoformat()
        available = _stored(store.conn, start_iso, end_iso, minutes, source) & scope
        missing = sorted(sid for sid in scope - available if sid[-2:] in live_markets)
        accepted, rejected = 0, 0
        for batch in _market_batches(missing, batch_size):
            left = deadline - monotonic()
            if stop or requests >= max_requests or left <= 0:
                break
            requests += 1
            try:
                rows, receipt = client.closed_bars(batch, minutes, min(request_timeout, left))
            except MinuteProviderError as exc:
                errors[exc.code] += 1
                stop = exc.code in STOP_CODES
                continue
            by_symbol, conflicts = {}, set()
            requested = set(batch)
            for row in rows:
                if row.get("ts_code") not in requested:
                    rejected += 1
                    continue
                try:
                    normalized = _normalize(row, minutes, end, receipt, source)
                except (KeyError, TypeError, ValueError, OverflowError):
                    rejected += 1
                    continue
                sid = normalized["security_id"]
                if sid in by_symbol and by_symbol[sid] != normalized:
                    conflicts.add(sid)
                by_symbol[sid] = normalized
            for sid in conflicts:
                del by_symbol[sid]
            accepted += _store_batch(store.conn, list(by_symbol.values()))
            rejected += len(conflicts)
            available.update(by_symbol)
        output.append({"timeframe": f"{minutes}m", "bar_end": end_iso, "inserted": accepted,
                       "rejected_rows": rejected, "coverage": _coverage(symbols, available),
                       "missing_symbols": len(scope - available)})
    complete = all(window["missing_symbols"] == 0 for window in output)
    has_data = any(window["missing_symbols"] < len(scope) for window in output)
    status = "SUCCESS" if complete else "PARTIAL" if has_data else "BLOCKED"
    return {"status": status, "source": source, "requests": requests, "errors": dict(errors),
            "windows": output}


def probe_minutes(client, *, symbols, minutes, end, cutoff, now=None):
    """Validate one provider response against an explicit minute deadline without writing."""
    end, cutoff = timestamp(end), timestamp(cutoff)
    now = timestamp(now if now is not None else datetime.now(timezone.utc))
    if (minutes not in MINUTE_FRAMES or not 1 <= len(symbols) <= 10
            or len(set(symbols)) != len(symbols)
            or any(not SECURITY_ID.fullmatch(sid) or sid[-2:] not in EXCHANGES for sid in symbols)):
        raise ValueError("probe requires 1–10 unique qualified SH, SZ or BJ equity codes")
    local = end.astimezone(SHANGHAI)
    start = local - timedelta(minutes=minutes)
    sessions = ((time(9, 30), time(11, 30)), (time(13), time(15)))
    cutoff_local = cutoff.astimezone(SHANGHAI)
    if (not end <= now or not end <= cutoff <= end + timedelta(minutes=minutes)
            or cutoff_local.date() != local.date()
            or local.second or local.microsecond
            or not any(begin <= start.time() < local.time() <= cutoff_local.time() <= finish
                       and (start.hour * 60 + start.minute - begin.hour * 60 - begin.minute) % minutes == 0
                       for begin, finish in sessions)):
        raise ValueError("probe requires a completed aligned window and a same-session cutoff within one bar interval of its end")
    result = {"source": SOURCE, "timeframe": f"{minutes}m", "bar_end": end.isoformat(),
              "acceptance_cutoff": cutoff.isoformat(), "requested": symbols}
    try:
        rows, receipt = client.closed_bars(symbols, minutes, 5)
    except MinuteProviderError as exc:
        return {**result, "status": "BLOCKED", "reason": exc.code}
    receipt = timestamp(receipt)
    observed, verified, conflicts = {}, {}, set()
    for row in rows:
        sid = row.get("ts_code")
        if sid not in symbols:
            continue
        try:
            actual = timestamp(_bar_end(row))
            if sid not in observed or actual > observed[sid]:
                observed[sid] = actual
            if actual != end:
                continue
            bar = _normalize(row, minutes, end, receipt)
            if sid in verified and verified[sid] != bar:
                conflicts.add(sid)
            verified[sid] = bar
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    valid = set(verified) - conflicts
    on_time = valid if receipt <= cutoff else set()
    coverage = _coverage(symbols, on_time)
    valid_by_market = Counter(sid[-2:] for sid in valid)
    for market, counts in coverage.items():
        counts["valid"] = valid_by_market[market]
        counts["on_time"] = counts.pop("available")
    return {**result, "status": "SUCCESS" if len(on_time) == len(symbols) else "PARTIAL" if on_time else "BLOCKED",
            "received_at": receipt.isoformat(), "latency_seconds": (receipt - end).total_seconds(),
            "coverage": coverage, "observations": {
                sid: {"latest_bar_end": observed[sid].isoformat() if sid in observed else None,
                      "expected_bar_valid": sid in valid,
                      "on_time": sid in on_time}
                for sid in symbols
            }}


def backfill_minutes(store, client, *, start, end, minutes=60, symbols=None, start_after=None,
                     max_requests=24, wall_seconds=35, now=None):
    """Fetch completed historical sessions with current, never backdated, receipt."""
    now = timestamp(now if now is not None else datetime.now(timezone.utc))
    if (minutes not in MINUTE_FRAMES or not 0 <= (end - start).days <= 60
            or end >= now.astimezone(SHANGHAI).date() or not 1 <= max_requests <= 100
            or not 0 < wall_seconds <= 60):
        raise ValueError("backfill requires up to 61 elapsed calendar days and a valid timeframe/budget")
    if not minute_storage_available(store):
        return {"status": "BLOCKED", "reason": "MINUTE_STORAGE_LOW", "requests": 0, "inserted": 0}
    universe = _equity_symbols(store, now, symbols)
    eligible = [sid for sid in universe if start_after is None or sid > start_after]
    deadline = monotonic() + wall_seconds
    covered, failures = set(), {}
    observed_intervals = Counter()
    inserted, requests = 0, 0
    cursor = start_after
    source = client.historical_source
    sessions = {row[0] for row in store.conn.execute("""
        SELECT trade_date FROM trading_calendar WHERE trade_date BETWEEN ? AND ? AND is_trading_day = 1
    """, (start.isoformat(), end.isoformat()))}
    if not sessions:
        return {"status": "BLOCKED", "reason": "HISTORICAL_CALENDAR_MISSING",
                "source": source, "requests": 0, "inserted": 0}
    for sid in eligible:
        left = deadline - monotonic()
        if requests >= max_requests or left <= 0:
            break
        requests += 1
        try:
            rows, receipt = client.historical_bars(sid, minutes, start, end, min(5, left))
        except MinuteProviderError as exc:
            failures[sid] = exc.code
            if (exc.code in STOP_CODES or exc.code.startswith("BAOSTOCK_LOGIN_")
                    or exc.code.endswith(("_10001011", "_10002006", "_10002007", "_10002008"))):
                break
            cursor = sid
            continue
        validated, conflicts = {}, set()
        for row in rows:
            try:
                event = _bar_end(row)
                if row.get("ts_code") != sid or event.date().isoformat() not in sessions:
                    raise ValueError("out-of-range or unexpected symbol")
                normalized = _normalize(row, minutes, event, receipt, source)
                if event in validated and validated[event] != normalized:
                    conflicts.add(event)
                validated[event] = normalized
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        for event in conflicts:
            del validated[event]
        if validated:
            inserted += _store_batch(store.conn, list(validated.values()))
            covered.add(sid)
            observed_intervals[sid[-2:]] += len(validated)
            if len(validated) < len(sessions) * (240 // minutes):
                failures[sid] = "MISSING_HISTORICAL_INTERVALS"
        else:
            failures[sid] = "NO_VERIFIED_HISTORICAL_BARS"
        cursor = sid
    pending = sum(cursor is None or sid > cursor for sid in eligible)
    if not eligible:
        status = "SKIPPED"
    elif not covered:
        status = "BLOCKED"
    elif failures or pending:
        status = "PARTIAL"
    else:
        status = "SUCCESS"
    coverage = _coverage(eligible, covered)
    for market, group in coverage.items():
        group["available_intervals"] = observed_intervals[market]
        group["expected_intervals"] = group["requested"] * len(sessions) * (240 // minutes)
    return {"status": status, "source": source, "requests": requests, "inserted": inserted,
            "timeframe": f"{minutes}m", "start": start.isoformat(), "end": end.isoformat(),
            "trading_sessions": len(sessions), "coverage": coverage, "failures": failures,
            "not_attempted_or_retryable": pending, "resume_after": cursor if pending else None}


def prune_minutes(store, *, now=None, tail_days=10, hourly_days=60, limit=5000):
    """Explicitly remove expired observations from this collector only."""
    now = timestamp(now if now is not None else datetime.now(timezone.utc)).astimezone(SHANGHAI)
    if not 1 <= tail_days <= hourly_days or not 1 <= limit <= 20000:
        raise ValueError("invalid minute retention limits")
    removed = {}
    for frame in MINUTE_FRAMES:
        if not minute_pruning_available(store):
            return {"status": "BLOCKED", "reason": "MINUTE_PRUNE_STORAGE_LOW", "removed": removed}
        days = hourly_days if frame == 60 else tail_days
        cutoff = timestamp(datetime.combine(now.date() - timedelta(days=days), time.min, SHANGHAI)).isoformat()
        def delete():
            return store.conn.execute("""
                DELETE FROM picker_bar WHERE rowid IN (
                    SELECT rowid FROM picker_bar WHERE timeframe = ? AND bar_start < ? AND source IN (?, ?, ?, ?, ?)
                    ORDER BY bar_start LIMIT ?
                )
            """, (f"{frame}m", cutoff, SOURCE, HISTORICAL_SOURCE, BAOSTOCK_SOURCE, BAOSTOCK_ROLLUP_SOURCE, XT_SOURCE, limit)).rowcount
        removed[f"{frame}m"] = store.write(delete)
    return {"status": "SUCCESS", "removed": removed}


class _BaoStockDeadline(BaseException):
    pass


@contextmanager
def _baostock_deadline(seconds):
    def expire(signum, frame):
        # BaoStock catches Exception internally; the CLI must still be bounded if a socket closes mid-response.
        raise _BaoStockDeadline

    previous_handler = signal.signal(signal.SIGALRM, expire)
    previous_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(5)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        socket.setdefaulttimeout(previous_timeout)


def _run_backfill(store, args, symbols, token):
    kwargs = {"symbols": symbols, "max_requests": args.max_requests, "start": args.start, "end": args.end,
              "minutes": args.minutes, "start_after": args.start_after}
    if args.provider == "tushare":
        return backfill_minutes(store, TushareMinuteClient(token), **kwargs)
    try:
        import baostock
    except ImportError:
        return {"status": "BLOCKED", "reason": "BAOSTOCK_SDK_NOT_INSTALLED"}
    from .baostock_backfill import RESTRICTED, _clear_errors, _pause, _provider_disconnected, _reserve

    if not 1 <= args.max_requests <= 100:
        raise ValueError("manual backfill allows 1–100 requests")
    with baostock_session_lock() as locked:
        if not locked:
            return {"status": "SKIPPED", "reason": "BAOSTOCK_WORKER_ALREADY_RUNNING"}
        reason = _reserve(store, datetime.now(timezone.utc), args.max_requests + 2, 12000)
        if reason:
            return {"status": "BLOCKED", "reason": reason}
        try:
            with _baostock_deadline(45), closing(BaoStockHistoryClient(baostock, gap=1)) as client:
                result = backfill_minutes(store, client, **kwargs)
        except _BaoStockDeadline:
            code = "BAOSTOCK_RESPONSE_TIMEOUT"
            _pause(store, datetime.now(timezone.utc), code)
            return {"status": "BLOCKED", "reason": code}
        for failure in result.get("failures", {}).values():
            if _provider_disconnected(failure):
                _pause(store, datetime.now(timezone.utc), failure, restricted=failure.endswith(f"_{RESTRICTED}"))
                break
        else:
            if any(group["available"] for group in result.get("coverage", {}).values()):
                _clear_errors(store)
        return result


def main():
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    live = commands.add_parser("refresh")
    history = commands.add_parser("backfill")
    probe = commands.add_parser("probe", help="read-only rt_min acceptance probe, no database needed")
    probe.add_argument("--symbols", default="600000.SH,000001.SZ,920163.BJ")
    probe.add_argument("--minutes", type=int, required=True, choices=MINUTE_FRAMES)
    probe.add_argument("--bar-end", type=datetime.fromisoformat, required=True)
    probe.add_argument("--cutoff", type=datetime.fromisoformat, required=True)
    for command in (live, history):
        command.add_argument("--symbols", help="comma-separated qualified codes; defaults to ATI's equity universe")
    live.add_argument("--max-requests", type=int, default=DEFAULT_LIVE_REQUESTS)
    history.add_argument("--max-requests", type=int, default=24)
    live.add_argument("--provider", choices=("tushare", "xtquant"), default="tushare")
    live.add_argument("--xt-contract", default=os.environ.get("ATI_XTQUANT_MINUTE_CONTRACT"),
                      help="path to gateway-bound, verified market contracts")
    live.add_argument("--prune", action="store_true", help="remove expired collector rows in bounded batches")
    history.add_argument("--provider", choices=("tushare", "baostock"), default="tushare")
    history.add_argument("--start", required=True, type=date.fromisoformat)
    history.add_argument("--end", required=True, type=date.fromisoformat)
    history.add_argument("--minutes", type=int, default=60, choices=MINUTE_FRAMES)
    history.add_argument("--start-after")
    prune = commands.add_parser("prune")
    prune.add_argument("--tail-days", type=int, default=10)
    prune.add_argument("--hourly-days", type=int, default=60)
    args = parser.parse_args()
    token = os.environ.get("TUSHARE_TOKEN", "").strip()
    if (args.command == "probe" or args.command in {"refresh", "backfill"} and args.provider == "tushare") and not token:
        print(json.dumps({"status": "BLOCKED", "reason": "TUSHARE_TOKEN_MISSING"}))
        return 1
    if args.command == "probe":
        try:
            result = probe_minutes(TushareMinuteClient(token), symbols=args.symbols.split(","),
                                   minutes=args.minutes, end=args.bar_end, cutoff=args.cutoff)
        except ValueError as exc:
            probe.error(str(exc))
        print(json.dumps(result))
        return int(result["status"] != "SUCCESS")
    client = None
    if args.command == "refresh":
        if args.provider == "xtquant":
            gateway = configured_gateway()
            try:
                client = XtMinuteClient(load_contract(args.xt_contract, gateway), gateway)
            except MinuteProviderError as exc:
                print(json.dumps({"status": "BLOCKED", "reason": exc.code}))
                return 1
        else:
            client = TushareMinuteClient(token)
    settings = load_settings()
    with closing(Store(settings.database_url)) as store:
        store.migrate()
        if args.command == "prune":
            result = prune_minutes(store, tail_days=args.tail_days, hourly_days=args.hourly_days)
        else:
            symbols = args.symbols.split(",") if args.symbols else None
            if args.command == "refresh":
                result = refresh_minutes(store, client, symbols=symbols,
                                         max_requests=args.max_requests)
                if args.prune and minute_pruning_available(store):
                    result["retention"] = prune_minutes(store)["removed"]
            else:
                result = _run_backfill(store, args, symbols, token)
    print(json.dumps(result))
    return int(result["status"] == "BLOCKED")


if __name__ == "__main__":
    raise SystemExit(main())
