"""Durable off-peak BaoStock history for verified Shanghai and Shenzhen equities."""
from argparse import ArgumentParser
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta, timezone
import json
from time import monotonic, sleep

from ..config import load_settings
from ..db.store import Store
from .asof import SHANGHAI, timestamp
from .baostock_history import BaoStockHistoryClient, MinuteProviderError, SOURCE, baostock_session_lock
from .minute_refresh import (
    BAOSTOCK_ROLLUP_SOURCE, _BaoStockDeadline, _baostock_deadline,
    _bar_end, _equity_symbols, _normalize, _store_batch, minute_pruning_available, minute_storage_available, prune_minutes,
)
from .snapshot import _aggregate

HISTORY_RELEASE = time(20)
TAIL_RETENTION = 10
HOURLY_RETENTION = 60
MAX_ATTEMPTS = 3
PRUNE_BATCH = 5000
MAX_PRUNE_PER_RUN = 60_000
LOW_SPACE_PRUNE_LIMIT = 15_000
RESTRICTED = "10001011"
NETWORK_ERRORS = {"10002006", "10002007", "10002008"}
NETWORK_BACKOFF = (30, 120, 300, 900, 3600)
TASK_KEY = ("security_id", "kind", "start_date", "end_date")


def _now():
    return datetime.now(timezone.utc)


def _day(now):
    return now.astimezone(SHANGHAI).date()


def _market_sessions(store, now):
    local = now.astimezone(SHANGHAI)
    target = local.date() if local.time() >= HISTORY_RELEASE else local.date() - timedelta(days=1)
    earliest = local.date() - timedelta(days=HOURLY_RETENTION)
    return [row[0] for row in store.conn.execute("""
        SELECT trade_date FROM trading_calendar
        WHERE is_trading_day = 1 AND trade_date BETWEEN ? AND ? ORDER BY trade_date
    """, (earliest.isoformat(), target.isoformat()))]


def _plan(store, now, symbols, warmup_days, days):
    local = now.astimezone(SHANGHAI)
    warmup_start = (local.date() - timedelta(days=warmup_days)).isoformat()
    tail_earliest = local.date() - timedelta(days=TAIL_RETENTION)
    if not days or days[-1] < tail_earliest.isoformat():
        return None, set()
    latest = days[-1]
    recent_days = [day for day in days if day >= tail_earliest.isoformat()]
    indexed = defaultdict(list)
    for row in store.conn.execute("""
        SELECT security_id, start_date, end_date, status, attempts
        FROM baostock_history_task
        WHERE kind='TAIL' AND status != 'EXPIRED' AND end_date >= ?
    """, (recent_days[0],)):
        indexed[row["security_id"]].append(row)
    initialized = {row[0] for row in store.conn.execute("""
        SELECT DISTINCT security_id FROM baostock_history_task WHERE kind = 'HOURLY_WARMUP'
    """)}
    previous_days = [day for day in days if warmup_start <= day < recent_days[0]]

    def write_tasks(batch, superseded):
        store.conn.executemany("""
            INSERT OR IGNORE INTO baostock_history_task
                (security_id, kind, start_date, end_date, expected_intervals)
            VALUES (?, ?, ?, ?, ?)
        """, batch)
        store.conn.executemany("""
            UPDATE baostock_history_task SET status='EXPIRED', reason='SUPERSEDED_BY_WINDOW', updated_at=?
            WHERE security_id=? AND kind='TAIL' AND start_date=? AND end_date=?
                AND status='PENDING' AND attempts=0
        """, superseded)

    for offset in range(0, len(symbols), 300):
        batch, superseded = [], []
        for sid in symbols[offset:offset+300]:
            reserved, untouched = set(), set()
            for row in indexed[sid]:
                start, end = row["start_date"], row["end_date"]
                if start == end and row["status"] == "PENDING" and not row["attempts"]:
                    untouched.add(start)
                else:
                    reserved.update(day for day in recent_days if start <= day <= end)
            group = []
            for day in [*recent_days, None]:
                if day is not None and day not in reserved:
                    group.append(day)
                    continue
                if not group:
                    continue
                batch.append((sid, "TAIL", group[0], group[-1], 48 * len(group)))
                if len(group) > 1:
                    superseded.extend((now.isoformat(), sid, date, date) for date in group if date in untouched)
                group = []
            if sid not in initialized and previous_days:
                batch.append((sid, "HOURLY_WARMUP", previous_days[0], previous_days[-1], len(previous_days) * 4))
        if batch:
            store.write(lambda: write_tasks(batch, superseded))
    return latest, set(days)


def _expire_old(store, now):
    today = _day(now)
    store.write(lambda: store.conn.execute("""
        UPDATE baostock_history_task SET status='EXPIRED', reason='WINDOW_EXPIRED', updated_at=?
        WHERE status IN ('PENDING','RETRY') AND
              ((kind='TAIL' AND end_date < ?) OR (kind='HOURLY_WARMUP' AND end_date < ?))
    """, (now.isoformat(), (today - timedelta(days=TAIL_RETENTION)).isoformat(),
          (today - timedelta(days=HOURLY_RETENTION)).isoformat())))


def _next_task(store, now, symbols):
    rows = store.conn.execute("""
        SELECT * FROM baostock_history_task WHERE status IN ('PENDING','RETRY')
        AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
        ORDER BY kind DESC, end_date DESC, security_id
    """, (timestamp(now).isoformat(),))
    return next((dict(row) for row in rows if row["security_id"] in symbols), None)


def _quota(store, now):
    day = _day(now).isoformat()
    return store.conn.execute("SELECT * FROM baostock_history_quota WHERE provider_day=?", (day,)).fetchone()


def _connection_state(store, kind):
    return store.conn.execute("SELECT * FROM baostock_connection_state WHERE kind=?", (kind,)).fetchone()


def _quota_report(store, now):
    row = _quota(store, now)
    return {"provider_day": _day(now).isoformat(), "reserved_requests": row["reserved_requests"] if row else 0}


def _preflight(store, now, requested, daily_limit):
    for kind in ("RESTRICTION", "NETWORK"):
        row = _connection_state(store, kind)
        if not row:
            continue
        if timestamp(row["pause_until"]) > now:
            return row["reason"]
    quota = _quota(store, now)
    if quota and quota["reserved_requests"] + requested > daily_limit:
        return "LOCAL_DAILY_LIMIT"
    return None


def _reserve(store, now, requested, daily_limit):
    def reserve():
        reason = _preflight(store, now, requested, daily_limit)
        if reason:
            return reason
        day = _day(now).isoformat()
        store.conn.execute("""
            INSERT INTO baostock_history_quota(provider_day,reserved_requests) VALUES (?,?)
            ON CONFLICT(provider_day) DO UPDATE
            SET reserved_requests=reserved_requests+excluded.reserved_requests
        """, (day, requested))
        return None
    return store.write(reserve)


def _pause(store, now, reason, restricted=False):
    kind = "RESTRICTION" if restricted else "NETWORK"
    year = _day(now).year if restricted else None
    def persist():
        previous = _connection_state(store, kind)
        count = previous["occurrences"] + 1 if previous and previous["restriction_year"] == year else 1
        seconds = 6 * 3600 * count if restricted else NETWORK_BACKOFF[min(count - 1, len(NETWORK_BACKOFF) - 1)]
        until = now + timedelta(seconds=seconds)
        store.conn.execute("""
            INSERT INTO baostock_connection_state
                (kind,pause_until,reason,occurrences,restriction_year)
            VALUES (?,?,?,?,?)
            ON CONFLICT(kind) DO UPDATE SET pause_until=excluded.pause_until, reason=excluded.reason,
                occurrences=excluded.occurrences, restriction_year=excluded.restriction_year
        """, (kind, timestamp(until).isoformat(), reason, count, year))
    store.write(persist)


def _clear_errors(store):
    if _connection_state(store, "NETWORK"):
        store.write(lambda: store.conn.execute("DELETE FROM baostock_connection_state WHERE kind='NETWORK'"))


def _provider_disconnected(code):
    return (code.rsplit("_", 1)[-1] in {RESTRICTED, *NETWORK_ERRORS}
            or code.startswith("BAOSTOCK_LOGIN_") or code == "BAOSTOCK_RESPONSE_TIMEOUT")


def _connection_report(store):
    return {row["kind"]: dict(row) for row in store.conn.execute("SELECT * FROM baostock_connection_state")}


def _plan_checkpoint(store, now, key, latest):
    prior = store.conn.execute("SELECT target_session FROM baostock_plan_checkpoint WHERE scope=?", (key,)).fetchone()
    if not prior or prior[0] != latest:
        return False, True
    due = store.conn.execute("""
        SELECT 1 FROM baostock_history_task WHERE status IN ('PENDING','RETRY')
        AND (next_attempt_at IS NULL OR next_attempt_at <= ?) LIMIT 1
    """, (timestamp(now).isoformat(),)).fetchone()
    return True, bool(due)


def _task_records(rows, task, sessions, receipt):
    minutes = 5 if task["kind"] == "TAIL" else 60
    validated, conflicts = {}, set()
    for row in rows:
        try:
            end = _bar_end(row)
            local_date = end.date().isoformat()
            if (row.get("ts_code") != task["security_id"] or local_date not in sessions
                    or not task["start_date"] <= local_date <= task["end_date"]):
                continue
            normalized = _normalize(row, minutes, end, receipt, SOURCE)
            if end in validated and validated[end] != normalized:
                conflicts.add(end)
            validated[end] = normalized
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    for session in conflicts:
        del validated[session]
    records = [validated[end] for end in sorted(validated)]
    hourly = {}
    if minutes == 5:
        _aggregate({timestamp(row["bar_start"]): row for row in records}, hourly, 5, 60)
    return records, [dict(row, source=BAOSTOCK_ROLLUP_SOURCE) for row in hourly.values()]


def _save_task(store, task, now, status, records=(), hourly=(), reason=None, retry_latest=False):
    first = records[0]["bar_end"] if records else None
    last = records[-1]["bar_end"] if records else None
    latest = [row for row in records if row["bar_end"][:10] == task["end_date"]]
    latest_first = latest[0]["bar_end"] if latest else None
    latest_last = latest[-1]["bar_end"] if latest else None
    attempts = task["attempts"] + 1
    retry_at = timestamp(now + timedelta(minutes=15 * attempts)).isoformat() if status == "RETRY" else None
    def save():
        inserted = _store_batch(store.conn, [*records, *hourly])
        store.conn.execute("""
            UPDATE baostock_history_task SET status=?,attempts=?,next_attempt_at=?,updated_at=?,first_bar_end=COALESCE(?, first_bar_end),
                last_bar_end=COALESCE(?, last_bar_end),available_intervals=MAX(?, available_intervals),reason=?,
                last_session_intervals=MAX(?, last_session_intervals),
                last_session_first_bar_end=COALESCE(?, last_session_first_bar_end),
                last_session_last_bar_end=COALESCE(?, last_session_last_bar_end)
            WHERE security_id=? AND kind=? AND start_date=? AND end_date=?
        """, (status, attempts, retry_at, now.isoformat(), first, last, len(records), reason,
              len(latest), latest_first, latest_last, *[task[key] for key in TASK_KEY]))
        if retry_latest:
            store.conn.execute("""
                INSERT OR IGNORE INTO baostock_history_task
                    (security_id,kind,start_date,end_date,status,attempts,next_attempt_at,expected_intervals,reason)
                VALUES (?,'TAIL',?,?,'RETRY',1,?,48,'CURRENT_SESSION_NOT_YET_COMPLETE')
            """, (task["security_id"], task["end_date"], task["end_date"], timestamp(now + timedelta(minutes=15)).isoformat()))
            # Some existing installations already queued this date as a one-day
            # task. Reuse the checkpoint if its untouched fetch was superseded.
            store.conn.execute("""
                UPDATE baostock_history_task SET status='RETRY',attempts=1,next_attempt_at=?,
                    reason='CURRENT_SESSION_NOT_YET_COMPLETE'
                WHERE security_id=? AND kind='TAIL' AND start_date=? AND end_date=?
                    AND status='EXPIRED' AND reason='SUPERSEDED_BY_WINDOW'
            """, (timestamp(now + timedelta(minutes=15)).isoformat(), task["security_id"], task["end_date"], task["end_date"]))
        return inserted
    return store.write(save)


@contextmanager
def _worker_session(client):
    with baostock_session_lock() as locked:
        try:
            yield locked
        finally:
            close = getattr(client, "close", None)
            if locked and close is not None:
                try:
                    with _baostock_deadline(5):
                        close()
                except _BaoStockDeadline:
                    pass


def _status(store, now):
    latest = store.conn.execute("""
        SELECT MAX(end_date) FROM baostock_history_task WHERE kind='TAIL' AND status!='EXPIRED'
    """).fetchone()[0]
    latest_tail = {}
    for row in store.conn.execute("""
        SELECT SUBSTR(security_id,-2) AS market, COUNT(*) AS symbols,
               SUM(available > 0) AS symbols_with_data,
               MIN(first) AS first_bar_end, MAX(last) AS last_bar_end,
               SUM(available) AS available_intervals, COUNT(*)*48 AS expected_intervals
        FROM (
            SELECT security_id, MAX(last_session_intervals) AS available,
                MIN(last_session_first_bar_end) AS first, MAX(last_session_last_bar_end) AS last
            FROM baostock_history_task WHERE kind='TAIL' AND end_date=? AND status!='EXPIRED'
            GROUP BY security_id
        ) GROUP BY market
    """, (latest,)):
        latest_tail[row["market"]] = {key: row[key] for key in row.keys() if key != "market"}
    statuses = {}
    for row in store.conn.execute("""
        SELECT SUBSTR(security_id,-2) AS market, kind, status, COUNT(*) AS symbols,
               MIN(first_bar_end) AS first_bar_end, MAX(last_bar_end) AS last_bar_end,
               SUM(available_intervals) AS available_intervals, SUM(expected_intervals) AS expected_intervals
        FROM baostock_history_task GROUP BY market,kind,status
    """):
        statuses.setdefault(row["market"], {}).setdefault(row["kind"], {})[row["status"]] = {
            key: row[key] for key in ("symbols", "first_bar_end", "last_bar_end",
                                     "available_intervals", "expected_intervals")
        }
    pending = sum(group[state]["symbols"] for market in statuses.values() for group in market.values()
                  for state in ("PENDING", "RETRY") if state in group)
    return {"coverage": statuses, "pending_tasks": pending, "latest_tail_session": latest, "latest_tail": latest_tail,
            "quota": _quota_report(store, now), "connection": _connection_report(store)}


def run_worker(store, client, *, symbols=None, daily_limit=12000, gap=1, max_requests=450,
               wall_seconds=520, warmup_days=54, clock=_now, allow_market_hours=False):
    if not 10 <= daily_limit <= 20000 or not .2 <= gap <= 60 or not 1 <= max_requests <= 3600:
        raise ValueError("invalid BaoStock request budget")
    if not 1 <= wall_seconds <= 3600 or not 1 <= warmup_days <= HOURLY_RETENTION:
        raise ValueError("invalid BaoStock time or warm-up budget")
    now = clock()
    local = now.astimezone(SHANGHAI)
    if not allow_market_hours and time(9, 15) <= local.time() < time(15, 10):
        return {"status": "SKIPPED", "reason": "MARKET_HOURS"}
    with _worker_session(client) as locked:
        if not locked:
            return {"status": "SKIPPED", "reason": "BAOSTOCK_WORKER_ALREADY_RUNNING"}
        if not minute_storage_available(store):
            return {"status": "BLOCKED", "reason": "MINUTE_STORAGE_LOW"}
        reason = _preflight(store, now, 3, daily_limit)
        if reason:
            return {"status": "BLOCKED", "reason": reason, "connection": _connection_report(store),
                    "quota": _quota_report(store, now)}
        days = _market_sessions(store, now)
        if not days or date.fromisoformat(days[-1]) < _day(now) - timedelta(days=TAIL_RETENTION):
            return {"status": "BLOCKED", "reason": "HISTORICAL_CALENDAR_MISSING"}
        key = f"FULL:{warmup_days}" if symbols is None else None
        planned, due = _plan_checkpoint(store, now, key, days[-1]) if key else (False, True)
        if planned and not due:
            return {"status": "SKIPPED", "reason": "NO_DUE_HISTORY_TASKS", "target_session": days[-1]}
        selected = _equity_symbols(store, now, symbols)
        supported = [sid for sid in selected if sid[-2:] in {"SH", "SZ"}]
        if not supported:
            return {"status": "BLOCKED", "reason": "BAOSTOCK_SUPPORTED_UNIVERSE_MISSING"}
        latest, sessions = days[-1], set(days)
        if not planned:
            latest, sessions = _plan(store, now, supported, warmup_days, days)
            _expire_old(store, now)
            if key:
                store.write(lambda: store.conn.execute("""
                    INSERT INTO baostock_plan_checkpoint(scope,target_session) VALUES (?,?)
                    ON CONFLICT(scope) DO UPDATE SET target_session=excluded.target_session
                """, (key, latest)))
        scope = set(supported)
        deadline = monotonic() + wall_seconds
        next_request = monotonic()
        counts = Counter()
        reason = None
        for _ in range(max_requests):
            now = clock()
            if monotonic() >= deadline:
                reason = "WALL_LIMIT"
                break
            task = _next_task(store, now, scope)
            if task is None:
                break
            if counts["requests"] % 100 == 0 and not minute_storage_available(store):
                reason = "MINUTE_STORAGE_LOW"
                break
            wait = next_request - monotonic()
            if wait > 0:
                if monotonic() + wait >= deadline:
                    reason = "WALL_LIMIT"
                    break
                sleep(wait)
            # One request per history query, plus at most one login and one logout
            # per invocation. The bounded windows are below the SDK page size.
            reservation = 3 if not counts["requests"] else 1
            reason = _reserve(store, clock(), reservation, daily_limit)
            if reason:
                break
            counts["requests"] += 1
            next_request = monotonic() + gap
            try:
                with _baostock_deadline(min(15, max(1, deadline - monotonic()))):
                    rows, receipt = client.historical_bars(
                        task["security_id"], 5 if task["kind"] == "TAIL" else 60,
                        date.fromisoformat(task["start_date"]), date.fromisoformat(task["end_date"]), 5)
            except (MinuteProviderError, _BaoStockDeadline) as exc:
                now = clock()
                code = exc.code if isinstance(exc, MinuteProviderError) else "BAOSTOCK_RESPONSE_TIMEOUT"
                suffix = code.rsplit("_", 1)[-1]
                if _provider_disconnected(code):
                    _pause(store, now, code, restricted=suffix == RESTRICTED)
                    reason = code
                    break
                outcome = "RETRY" if task["attempts"] + 1 < MAX_ATTEMPTS else "FAILED"
                _save_task(store, task, now, outcome, reason=code)
                counts[outcome.lower()] += 1
                continue
            _clear_errors(store)
            records, hourly = _task_records(rows, task, sessions, receipt)
            expected = task["expected_intervals"]
            latest_incomplete = (
                task["kind"] == "TAIL" and task["end_date"] == _day(clock()).isoformat()
                and sum(row["bar_end"][:10] == task["end_date"] for row in records) < 48
            )
            retry_only_latest = latest_incomplete and task["start_date"] != task["end_date"]
            if latest_incomplete and not retry_only_latest and task["attempts"] + 1 < MAX_ATTEMPTS:
                outcome, detail = "RETRY", "CURRENT_SESSION_NOT_YET_COMPLETE"
            elif len(records) >= expected:
                outcome, detail = "DONE", None
            elif records:
                outcome, detail = "PARTIAL", "MISSING_HISTORICAL_INTERVALS"
            else:
                outcome, detail = "UNAVAILABLE", "NO_VERIFIED_HISTORICAL_BARS"
            counts["inserted"] += _save_task(store, task, clock(), outcome, records, hourly, detail,
                                              retry_latest=retry_only_latest)
            counts[outcome.lower()] += 1
        else:
            reason = "INVOCATION_REQUEST_LIMIT"
        health = _status(store, clock())
        if reason and not counts["inserted"] and reason not in {"INVOCATION_REQUEST_LIMIT", "WALL_LIMIT"}:
            status = "BLOCKED"
        elif reason or health["pending_tasks"] or counts["retry"] or counts["failed"] or counts["unavailable"] or counts["partial"]:
            status = "PARTIAL"
        else:
            status = "SUCCESS"
        return {"status": status, "reason": reason, "target_session": latest,
                "requested_symbols": len(selected), "supported_symbols": len(supported),
                "unsupported_bj": len(selected) - len(supported), "this_run": dict(counts), **health}


def _prune_after_backfill(store, inserted, *, now=None, low_space=False):
    """Keep pace with daily inserts while limiting each SQLite write."""
    remaining = LOW_SPACE_PRUNE_LIMIT if low_space else min(inserted, MAX_PRUNE_PER_RUN)
    removed = Counter()
    while remaining > 0 and minute_pruning_available(store):
        limit = min(PRUNE_BATCH, remaining)
        result = prune_minutes(store, now=now, limit=limit)
        batch = result["removed"]
        removed.update(batch)
        if result["status"] == "BLOCKED" or max(batch.values(), default=0) < limit:
            break
        remaining -= limit
    return dict(removed)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--symbols", help="comma-separated qualified codes; defaults to ATI's SH/SZ universe")
    parser.add_argument("--daily-limit", type=int, default=12000)
    parser.add_argument("--gap", type=float, default=1)
    parser.add_argument("--max-requests", type=int, default=450)
    parser.add_argument("--wall-seconds", type=float, default=520)
    parser.add_argument("--warmup-days", type=int, default=54)
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--repair-date", type=date.fromisoformat, help="repair native 15m/60m gaps for an explicit date and symbol list")
    parser.add_argument("--start-after", help="repair continuation cursor returned as last_completed")
    parser.add_argument("--allow-market-hours", action="store_true", help="allow a bounded inspection during market hours")
    parser.add_argument("--prune", action="store_true", help="remove expired minute data in bounded batches")
    args = parser.parse_args()
    if args.repair_date and (not args.symbols or args.status or args.prune or args.allow_market_hours):
        parser.error("--repair-date requires --symbols and runs off-market without --status or --prune")
    if args.start_after and not args.repair_date:
        parser.error("--start-after requires --repair-date")
    settings = load_settings()
    with closing(Store(settings.database_url)) as store:
        store.migrate()
        if args.status:
            result = _status(store, _now())
        else:
            try:
                import baostock
            except ImportError:
                print(json.dumps({"status": "BLOCKED", "reason": "BAOSTOCK_SDK_NOT_INSTALLED"}))
                return 1
            client = BaoStockHistoryClient(baostock, gap=args.gap)
            budget = dict(daily_limit=args.daily_limit, gap=args.gap, max_requests=args.max_requests,
                          wall_seconds=args.wall_seconds)
            if args.repair_date:
                from .baostock_repair import run_repair
                result = run_repair(store, client, day=args.repair_date, symbols=args.symbols.split(","),
                                    start_after=args.start_after, **budget)
            else:
                result = run_worker(store, client, symbols=args.symbols.split(",") if args.symbols else None,
                                    warmup_days=args.warmup_days, allow_market_hours=args.allow_market_hours, **budget)
            inserted = result.get("this_run", {}).get("inserted", 0)
            low_space = result.get("reason") == "MINUTE_STORAGE_LOW"
            if args.prune and (inserted or low_space):
                result["retention"] = _prune_after_backfill(store, inserted, low_space=low_space)
    print(json.dumps(result))
    return int(result.get("status") == "BLOCKED")


if __name__ == "__main__":
    raise SystemExit(main())
