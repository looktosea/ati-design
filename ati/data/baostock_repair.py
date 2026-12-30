"""Repair explicitly targeted historical 15m/60m gaps using native BaoStock bars."""
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from functools import lru_cache
import json
from math import isfinite

from .asof import SHANGHAI, complete_bars, timestamp
from .baostock_history import MinuteProviderError
from .minute_refresh import _equity_symbols, _normalize, _store_batch, minute_storage_available
from .snapshot import _aggregate, _ohlc


@lru_cache(maxsize=40)
def _windows(day, minutes):
    return frozenset(
        timestamp(datetime.combine(day, start, SHANGHAI) + timedelta(minutes=offset))
        for start in (time(9, 30), time(13))
        for offset in range(0, 120, minutes)
    )


def _stored_day(conn, sid, day, now):
    start = timestamp(datetime.combine(day, time(9, 30), SHANGHAI)).isoformat()
    end = timestamp(datetime.combine(day, time(15), SHANGHAI)).isoformat()
    for row in conn.execute("""
        SELECT payload_json, timeframe FROM picker_bar
        WHERE security_id=? AND timeframe IN ('1m','5m','15m','60m','1d')
          AND bar_start>=? AND bar_start<? AND is_complete=1 AND received_at<=?
          AND (price_basis='RAW' OR timeframe='1d')
        ORDER BY received_at
    """, (sid, start, end, timestamp(now).isoformat())):
        bar = json.loads(row["payload_json"])
        if complete_bars([bar], now) and _ohlc(bar):
            yield row["timeframe"], bar


def _traded(conn, sid, day, now, bars):
    def positive(row):
        return _ohlc(dict(row)) and all(
            isinstance(row[key], (int, float)) and isfinite(row[key]) and row[key] > 0
            for key in ("volume_shares", "turnover_cny")
        )

    close = timestamp(datetime.combine(day, time(15), SHANGHAI))
    if any(frame == "1d" and timestamp(bar["bar_end"]) == close and positive(bar) for frame, bar in bars):
        return True
    for row in conn.execute("""
        SELECT b.open,b.high,b.low,b.close,b.volume_shares,b.turnover_cny,h.received_at
        FROM picker_daily_observation b JOIN source_batch h ON h.batch_id=b.source_batch_id
        WHERE b.kind='STOCK' AND b.security_id=? AND b.trade_date=?
          AND b.received_at BETWEEN ? AND ? AND h.status='SUCCESS'
        UNION ALL
        SELECT b.open,b.high,b.low,b.close,b.volume_shares,b.turnover_cny,h.received_at
        FROM daily_bar b JOIN source_batch h ON h.batch_id=b.source_batch_id
        WHERE b.security_id=? AND b.trade_date=? AND h.status='SUCCESS'
    """, (sid, day.isoformat(), close.isoformat(), timestamp(now).isoformat(), sid, day.isoformat())):
        if close <= timestamp(row["received_at"]) <= now and positive(row):
            return True
    return False


def _missing(conn, sid, day, now):
    bars = list(_stored_day(conn, sid, day, now))
    if not _traded(conn, sid, day, now, bars):
        return {}
    by_source = defaultdict(lambda: defaultdict(dict))
    existing = defaultdict(set)
    for frame, bar in bars:
        if frame == "1d":
            continue
        minutes = int(frame[:-1])
        first = timestamp(bar["bar_start"])
        if first not in _windows(day, minutes) or timestamp(bar["bar_end"]) - first != timedelta(minutes=minutes):
            continue
        if any(not isinstance(bar.get(key), (int, float)) or not isfinite(bar[key]) or bar[key] < 0
               for key in ("volume_shares", "turnover_cny")):
            continue
        if (bar["volume_shares"] != int(bar["volume_shares"])
                or (bar["volume_shares"] == 0) != (bar["turnover_cny"] == 0)):
            continue
        if bar["volume_shares"] and not bar["low"] - .01 <= bar["turnover_cny"] / bar["volume_shares"] <= bar["high"] + .01:
            continue
        by_source[bar["source"]][minutes][first] = bar
        existing[minutes].add(first)
    for frames in by_source.values():
        _aggregate(frames[1], frames[5], 1, 5)
        for minutes in (15, 60):
            derived = {}
            _aggregate(frames[5], derived, 5, minutes)
            existing[minutes].update(derived)
    return {minutes: gaps for minutes in (15, 60)
            if (gaps := _windows(day, minutes) - existing[minutes])}


def _market_hours(now):
    return time(9, 15) <= now.astimezone(SHANGHAI).time() < time(15, 10)


def run_repair(store, client, *, day, symbols, daily_limit=12000, gap=1, max_requests=450,
               wall_seconds=520, start_after=None, clock=None):
    from .baostock_backfill import (
        HISTORY_RELEASE, RESTRICTED, SOURCE, TAIL_RETENTION, _BaoStockDeadline, _bar_end,
        _baostock_deadline, _clear_errors, _day, _now, _pause, _provider_disconnected,
        _quota_report, _reserve, _worker_session, monotonic, sleep,
    )

    if not symbols:
        raise ValueError("historical repair requires explicit --symbols")
    if not (10 <= daily_limit <= 20000 and .2 <= gap <= 60 and 1 <= max_requests <= 3600
            and 1 <= wall_seconds <= 3600):
        raise ValueError("invalid BaoStock repair budget")
    clock = clock or _now
    now = clock()
    if _market_hours(now):
        return {"status": "SKIPPED", "reason": "MARKET_HOURS"}
    release = datetime.combine(day, HISTORY_RELEASE, SHANGHAI)
    if now < release or day < _day(now) - timedelta(days=TAIL_RETENTION):
        return {"status": "BLOCKED", "reason": "OUTSIDE_RELEASE_OR_RETENTION"}
    if not store.conn.execute("SELECT 1 FROM trading_calendar WHERE trade_date=? AND is_trading_day=1",
                              (day.isoformat(),)).fetchone():
        return {"status": "BLOCKED", "reason": "HISTORICAL_CALENDAR_MISSING"}
    selected = _equity_symbols(store, now, symbols)
    supported = [sid for sid in selected if sid[-2:] in {"SH", "SZ"}]
    if start_after is not None and start_after not in {f"{sid}:{m:02d}" for sid in supported for m in (15, 60)}:
        raise ValueError("--start-after must be a selected SH/SZ SYMBOL:15 or SYMBOL:60")
    with _worker_session(client) as locked:
        if not locked:
            return {"status": "SKIPPED", "reason": "BAOSTOCK_WORKER_ALREADY_RUNNING"}
        deadline = monotonic() + wall_seconds
        next_request = monotonic()
        counts = Counter()
        reason = last = None
        for sid in supported:
            if monotonic() >= deadline:
                reason = "WALL_LIMIT"
                break
            for minutes, gaps in _missing(store.conn, sid, day, clock()).items():
                key = f"{sid}:{minutes:02d}"
                if start_after is not None and key <= start_after:
                    continue
                if counts["requests"] >= max_requests:
                    reason = "INVOCATION_REQUEST_LIMIT"
                    break
                wait = max(0, next_request - monotonic())
                if monotonic() + wait >= deadline:
                    reason = "WALL_LIMIT"
                    break
                if not minute_storage_available(store):
                    reason = "MINUTE_STORAGE_LOW"
                    break
                if wait:
                    sleep(wait)
                request_time = clock()
                if _market_hours(request_time):
                    reason = "MARKET_HOURS"
                    break
                reason = _reserve(store, request_time, 1 if counts["requests"] else 3, daily_limit)
                if reason:
                    break
                counts["requests"] += 1
                next_request = monotonic() + gap
                try:
                    with _baostock_deadline(min(15, max(1, deadline - monotonic()))):
                        rows, receipt = client.historical_bars(sid, minutes, day, day, 5)
                except (MinuteProviderError, _BaoStockDeadline) as exc:
                    code = exc.code if isinstance(exc, MinuteProviderError) else "BAOSTOCK_RESPONSE_TIMEOUT"
                    if _provider_disconnected(code):
                        _pause(store, clock(), code, restricted=code.rsplit("_", 1)[-1] == RESTRICTED)
                        reason = code
                        break
                    counts["failed_requests"] += 1
                    last = key
                    continue
                _clear_errors(store)
                valid, conflicts = {}, set()
                for row in rows:
                    try:
                        end = _bar_end(row)
                        start = timestamp(end - timedelta(minutes=minutes))
                        if row["ts_code"] != sid or start not in gaps:
                            continue
                        bar = _normalize(row, minutes, end, receipt, SOURCE)
                        if start in valid and valid[start] != bar:
                            conflicts.add(start)
                        valid[start] = bar
                    except (KeyError, TypeError, ValueError, OverflowError):
                        continue
                # Serialize the final check with writes by other collectors.
                def save():
                    missing = _missing(store.conn, sid, day, clock()).get(minutes, set())
                    return _store_batch(store.conn, [bar for start, bar in valid.items()
                                                    if start in missing and start not in conflicts])

                counts["inserted"] += store.write(save)
                counts["unfilled_windows"] += len(gaps - (valid.keys() - conflicts))
                last = key
            if reason:
                break
        bounded = {"WALL_LIMIT", "INVOCATION_REQUEST_LIMIT", "MARKET_HOURS"}
        status = ("BLOCKED" if reason and not counts["inserted"] and reason not in bounded else
                  "PARTIAL" if reason or counts["unfilled_windows"] or counts["failed_requests"] else "SUCCESS")
        return {"status": status, "reason": reason, "target_session": day.isoformat(), "last_completed": last,
                "unsupported_bj": len(selected) - len(supported), "this_run": dict(counts),
                "quota": _quota_report(store, clock())}
