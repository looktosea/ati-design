"""Download official Fuyao completed raw daily bars without rewriting past observations."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
import json
import sqlite3
from math import isfinite
from time import sleep

from ..adapters.fuyao import FuyaoAuthError, FuyaoClient, FuyaoDailyLimitError, FuyaoError, _items, _ts
from ..config import load_settings
from ..db.store import Store
from .asof import SHANGHAI, timestamp
from .intraday_collector import DEFAULT_BENCHMARK
from .snapshot import MINIMUM_DAILY_HISTORY, _ohlc

WINDOW_DAYS = 550
BATCH_SIZE = 10
RECENT_RETRY_DAYS = 7
REPAIR_INTERVAL_DAYS = 14


def _day(value):
    if isinstance(value, (int, float)):
        stamp = _ts(value)
        if stamp is None:
            raise ValueError("invalid epoch milliseconds")
        return stamp.astimezone(SHANGHAI).date()
    return date.fromisoformat(value)


def _calendar(client, store, lower, upper):
    envelope, batch = client.trading_days(lower.strftime("%Y%m%d"), upper.strftime("%Y%m%d"))
    response = _items(envelope.data)
    days = sorted({_day(row.get("date") or row["date_ms"]) for row in response})
    if any(not lower <= day <= upper or day.weekday() >= 5 for day in days):
        raise ValueError("Fuyao calendar returned out-of-range trading dates")
    batch_id = store.insert_source_batch(batch, {"calendar_start": lower.isoformat(), "calendar_end": upper.isoformat()})
    # Keep the already-known version so refreshing today does not erase past calendar visibility.
    values = [(day.isoformat(), batch_id) for day in days]
    store.write(lambda: store.conn.executemany(
        "INSERT OR IGNORE INTO trading_calendar VALUES (?,1,NULL,?)", values))
    return days


def _universe(client, store):
    pages = client.current_a_shares_all()
    roster = {}
    catalog = []
    for envelope, batch in pages:
        batch_id = store.insert_source_batch(batch, {"daily_refresh": "current_universe"})
        rows = []
        for entry in _items(envelope.data):
            sid = entry.get("thscode")
            if not sid or not sid.endswith((".SH", ".SZ", ".BJ")):
                continue
            listed = _day(entry["list_date"]) if entry.get("list_date") else None
            roster[sid] = listed
            rows.append(dict(entry, listed_date=listed.isoformat() if listed else None))
        catalog.append((rows, batch_id, timestamp(batch.received_at).isoformat()))
    if not {"SH", "SZ", "BJ"}.issubset({sid.rsplit(".", 1)[1] for sid in roster}):
        raise ValueError("Fuyao current catalog did not return all three A-share exchanges")
    for envelope, _ in pages:
        total = envelope.data.get("total") if isinstance(envelope.data, dict) else None
        if total is not None and int(total) != len(roster):
            raise ValueError("Fuyao current catalog had incomplete pagination")
    cutoff = max(receipt for _, _, receipt in catalog)
    previous = {}
    for row in store.conn.execute("""
        SELECT security_id, name, listed_date, exchange
        FROM security_master_snapshot
        WHERE valid_from <= ? ORDER BY valid_from, snapshot_version
    """, (cutoff,)):
        previous[row["security_id"]] = row
    for rows, batch_id, receipt in catalog:
        changed = []
        for entry in rows:
            sid = entry["thscode"]
            old = previous.get(sid)
            current = (entry.get("name"), entry["listed_date"], entry.get("exchange") or sid.rsplit(".", 1)[1])
            if old is None or current != (old["name"], old["listed_date"], old["exchange"]):
                changed.append(entry)
        if changed:
            store.insert_security_rows(changed, batch_id, "fuyao-daily-refresh-v1", receipt)
    return roster


def _industries(client, store):
    envelope, batch = client.index_catalog("industry")
    rows = _items(envelope.data)
    ids = {row["thscode"] for row in rows if row.get("thscode")}
    if not ids:
        raise ValueError("Fuyao industry catalog was empty")
    batch_id = store.insert_source_batch(batch, {"daily_refresh": "industry_catalog"})
    # Existing identities retain their earliest known effective interval.
    existing = {row[0] for row in store.conn.execute("SELECT index_id FROM index_master WHERE kind='industry'")}
    store.insert_index_catalog((row for row in rows if row.get("thscode") and row["thscode"] not in existing),
                               batch_id, valid_from=timestamp(batch.received_at).isoformat(), kind="industry")
    return sorted(ids | {DEFAULT_BENCHMARK})


def _known_dates(conn, kind, sid, lower, upper):
    rows = conn.execute("""
        SELECT DISTINCT trade_date FROM picker_daily_observation
        WHERE kind=? AND security_id=? AND trade_date BETWEEN ? AND ?
    """, (kind, sid, lower.isoformat(), upper.isoformat()))
    known = {_day(row[0]) for row in rows}
    if kind == "INDEX" and sid == DEFAULT_BENCHMARK:
        # The exact CSI index can be supplied by a verified official CSI archive.
        start = timestamp(datetime.combine(lower, time(9, 30), SHANGHAI)).isoformat()
        end = timestamp(datetime.combine(upper, time(9, 30), SHANGHAI)).isoformat()
        current = datetime.now(timezone.utc).isoformat()
        official = conn.execute("""
            SELECT DISTINCT substr(bar_start,1,10) FROM picker_bar
            WHERE security_id=? AND timeframe='1d' AND price_basis='RAW'
              AND bar_start BETWEEN ? AND ? AND is_complete=1
              AND event_time <= received_at AND received_at <= ? AND decision_cutoff <= ?
              AND bar_end <= event_time
        """, (sid, start, end, current, current))
        known.update(_day(row[0]) for row in official)
    return known


def _parse_groups(data, adjust):
    if not isinstance(data, dict) or data.get("interval") != "1d" or data.get("adjust") != adjust:
        raise ValueError("Fuyao history interval or adjustment does not match request")
    if not isinstance(data.get("item"), list):
        raise ValueError("Fuyao history batch has no group list")
    groups = {}
    for group in data["item"]:
        sid = group.get("thscode")
        rows = group.get("item")
        if not sid or not isinstance(rows, list) or sid in groups:
            raise ValueError("Fuyao history batch has a malformed or duplicate group")
        groups[sid] = rows
    return groups


def _bar(row, sessions, received_at, *, kind):
    day = _day(row.get("date") or row.get("trade_date") or row["date_ms"])
    if day not in sessions or datetime.combine(day, time(15), SHANGHAI) > received_at:
        raise ValueError("daily bar must be a completed official session")
    values = {key: row.get(f"{key}_price", row.get(key)) for key in ("open", "high", "low", "close")}
    if not _ohlc(values):
        raise ValueError("daily bar invalid OHLC")
    volume, turnover = row.get("volume"), row.get("turnover")
    if kind == "STOCK" and (volume is None or turnover is None):
        raise ValueError("stock daily bar missing volume or turnover")
    for value in (volume, turnover):
        if value is not None and (type(value) not in (int, float) or not isfinite(value) or value < 0):
            raise ValueError("invalid daily volume or turnover")
    if volume == 0 and turnover == 0:
        # Some vendors carry a historical closing price across suspended sessions.
        return None
    previous = row.get("prev_close", row.get("prev_price"))
    if previous is not None and (type(previous) not in (int, float) or not isfinite(previous) or previous <= 0):
        raise ValueError("invalid previous close")
    return day, (*values.values(), previous, volume, turnover)


def _fetch(client, kind, ids, lower, upper):
    begin = int(datetime.combine(lower, time.min, SHANGHAI).timestamp() * 1000)
    finish = int(datetime.combine(upper + timedelta(days=1), time.min, SHANGHAI).timestamp() * 1000) - 1
    if kind == "STOCK":
        return client.daily_history_batch(ids, begin, finish, adjust="none")
    return client.request_and_save("/api/a-share-index/prices/historical-batch", {
        "thscodes": ",".join(ids), "interval": "1d", "start": begin, "end": finish,
    })


def _store_batch(store, kind, ids, envelope, batch, sessions, lower, upper):
    groups = _parse_groups(envelope.data, "none" if kind == "STOCK" else None)
    receipt = timestamp(batch.received_at)
    known_sessions = {day for day in sessions if lower <= day <= upper}
    batch_id = store.insert_source_batch(batch, {"kind": kind, "security_ids": ids})
    observations = {}
    problems = {}
    for sid in ids:
        if sid not in groups:
            problems[sid] = "SYMBOL_GROUP_MISSING"
            continue
        bars = {}
        for row in groups[sid]:
            try:
                bar = _bar(row, known_sessions, receipt, kind=kind)
                if bar is not None:
                    day, values = bar
                    if day in bars and values != bars[day]:
                        raise ValueError("conflicting duplicate date")
                    bars[day] = values
            except (KeyError, TypeError, ValueError):
                problems[sid] = "INVALID_OR_CONFLICTING_BAR"
                bars.clear()
                break
        if sid in problems:
            continue
        if not bars:
            problems[sid] = "NO_VALID_SESSIONS"
        observations[sid] = bars

    def persist():
        inserted = 0
        for sid, bars in observations.items():
            prior_rows = store.conn.execute("""
                SELECT trade_date, open, high, low, close, prev_close, volume_shares, turnover_cny
                FROM picker_daily_observation WHERE kind=? AND security_id=? AND trade_date BETWEEN ? AND ?
                  AND received_at <= ?
                ORDER BY received_at
            """, (kind, sid, lower.isoformat(), upper.isoformat(), receipt.isoformat()))
            latest = {_day(row[0]): tuple(row)[1:] for row in prior_rows}
            values = [(kind, sid, day.isoformat(), receipt.isoformat(), batch_id, *bar)
                      for day, bar in bars.items() if latest.get(day) != bar]
            cur = store.conn.executemany("""
                INSERT OR IGNORE INTO picker_daily_observation VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """, values)
            inserted += cur.rowcount
            store.conn.execute("""
                INSERT INTO picker_daily_checkpoint VALUES (?,?,?,?,?,?)
                ON CONFLICT(kind, security_id) DO UPDATE SET
                    start_date=CASE WHEN excluded.start_date <= picker_daily_checkpoint.start_date
                                    THEN excluded.start_date ELSE picker_daily_checkpoint.start_date END,
                    end_date=excluded.end_date,
                    checked_at=CASE WHEN excluded.start_date <= picker_daily_checkpoint.start_date
                                    THEN excluded.checked_at ELSE picker_daily_checkpoint.checked_at END,
                    source_batch_id=excluded.source_batch_id
                WHERE excluded.end_date >= picker_daily_checkpoint.end_date
            """, (kind, sid, lower.isoformat(), upper.isoformat(), receipt.isoformat(), batch_id))
        return inserted

    return store.write(persist) if observations else 0, problems


def refresh_daily(settings, store, *, start=None, end=None, codes=None, index_ids=None, max_batches=None,
                  now=None, client=None):
    """Resume via persisted date coverage. SUCCESS requires ready coverage for each requested code."""
    now = timestamp(now or datetime.now(timezone.utc))
    local = now.astimezone(SHANGHAI)
    latest_possible = local.date() if local.time() >= time(15) else local.date() - timedelta(days=1)
    if end is not None and end > latest_possible:
        raise ValueError("end must be no later than the latest completed session date")
    end = end or latest_possible
    explicit_start = start is not None
    start = start or (end - timedelta(days=WINDOW_DAYS))
    if not date(1990, 1, 1) <= start <= end or (end - start).days > WINDOW_DAYS:
        raise ValueError("daily refresh accepts an inclusive window up to 550 calendar days")
    if max_batches is not None and max_batches < 1:
        raise ValueError("max_batches must be positive")
    client = client or FuyaoClient(settings)
    sessions = [day for day in _calendar(client, store, start, max(end, local.date() + timedelta(days=1)))
                if start <= day <= end]
    if not sessions:
        return {"status": "FAILED", "reason": "NO_OFFICIAL_COMPLETED_SESSIONS", "inserted": 0}
    roster = {sid: None for sid in codes} if codes is not None else _universe(client, store)
    targets = {"STOCK": roster, "INDEX": dict.fromkeys(index_ids if index_ids is not None else _industries(client, store))}
    results = {"stock_count": len(targets["STOCK"]), "index_count": len(targets["INDEX"]),
               "start": start.isoformat(), "last_trading_date": sessions[-1].isoformat(),
               "sessions_in_window": len(sessions), "inserted": 0, "requests": 0, "ready": 0,
               "stock_strategy_history_ready": 0, "stock_new_listing": 0,
               "stock_short_history_ready": 0, "stock_pre_listing": 0}
    if not targets["STOCK"] and not targets["INDEX"]:
        raise ValueError("specify at least one stock or index")
    gaps = {}
    plans = defaultdict(list)
    ordered = [(kind, sid, listed) for kind, ids in targets.items() for sid, listed in sorted(ids.items())]
    all_sessions = set(sessions)
    checkpoints = {(row["kind"], row["security_id"]): row
                   for row in store.conn.execute("SELECT * FROM picker_daily_checkpoint")}

    def need(listed):
        if listed is None or listed <= sessions[0]:
            return all_sessions
        return {day for day in sessions if day >= listed}

    def ready(kind, sid, needed):
        if not needed:
            return True, set()
        known = _known_dates(store.conn, kind, sid, start, end) & needed
        return (sessions[-1] in known and len(known) >= min(MINIMUM_DAILY_HISTORY, len(needed))), known

    for kind, sid, listed in ordered:
        needed = need(listed)
        passed, known = ready(kind, sid, needed)
        if passed:
            continue
        required = min(MINIMUM_DAILY_HISTORY, len(needed))
        checkpoint = checkpoints.get((kind, sid))
        last_attempted = _day(checkpoint["end_date"]) if checkpoint else None
        broad_checked = (checkpoint and _day(checkpoint["start_date"]) <= min(needed)
                         and local.date() - timestamp(checkpoint["checked_at"]).astimezone(SHANGHAI).date()
                         < timedelta(days=REPAIR_INTERVAL_DAYS))
        if len(known) >= required and sessions[-1] not in known:
            lower = max(known) + timedelta(days=1)
            if checkpoint and not explicit_start:
                if last_attempted >= sessions[-1]:
                    continue
                lower = max(lower, last_attempted + timedelta(days=1))
        elif broad_checked and not explicit_start:
            if last_attempted >= sessions[-1]:
                continue
            lower = max(min(needed), last_attempted + timedelta(days=1),
                        sessions[-1] - timedelta(days=RECENT_RETRY_DAYS))
        else:
            lower = min(needed - known)
        # A missing benchmark identifier can produce a group-level Fuyao error.
        plans[(kind, lower, sid == DEFAULT_BENCHMARK and kind == "INDEX")].append(sid)
    errors = {}
    stopped = False
    for (kind, lower, _benchmark), ids in sorted(plans.items(), key=lambda item: (item[0][0] != "INDEX", item[0][1], not item[0][2])):
        if stopped:
            break
        for offset in range(0, len(ids), BATCH_SIZE):
            if max_batches is not None and results["requests"] >= max_batches:
                results["stop_reason"] = "MAX_BATCHES"
                stopped = True
                break
            if results["requests"] and settings.fuyao_request_gap_seconds:
                sleep(settings.fuyao_request_gap_seconds)
            group = ids[offset:offset+BATCH_SIZE]
            results["requests"] += 1
            try:
                envelope, batch = _fetch(client, kind, group, lower, sessions[-1])
                inserted, problems = _store_batch(store, kind, group, envelope, batch, sessions, lower, sessions[-1])
                results["inserted"] += inserted
                errors.update({(kind, sid): reason for sid, reason in problems.items()})
            except FuyaoAuthError:
                raise
            except FuyaoDailyLimitError:
                results["stop_reason"] = "FUYAO_DAILY_QUOTA"
                stopped = True
                break
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", 0) & 0xff not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                results["stop_reason"] = "DATABASE_BUSY"
                stopped = True
                errors.update({(kind, sid): "DATABASE_BUSY" for sid in group})
                break
            except (FuyaoError, OSError, TypeError, ValueError) as exc:
                errors.update({(kind, sid): type(exc).__name__ for sid in group})
    evidenced = 0
    for kind, sid, listed in ordered:
        needed = need(listed)
        passed, known = ready(kind, sid, needed)
        evidenced += bool(known)
        if kind == "STOCK":
            if not needed:
                results["stock_pre_listing"] += 1
            elif listed is not None and len(needed) < MINIMUM_DAILY_HISTORY:
                results["stock_new_listing"] += 1
                if passed:
                    results["stock_short_history_ready"] += 1
            if passed and len(needed) >= MINIMUM_DAILY_HISTORY:
                results["stock_strategy_history_ready"] += 1
        if passed and (kind, sid) not in errors:
            results["ready"] += 1
        else:
            gaps[f"{kind}:{sid}"] = {"available": len(known) if known else 0,
                                     "required": min(MINIMUM_DAILY_HISTORY, len(needed)),
                                     "reason": errors.get((kind, sid),
                                                          "LATEST_SESSION_MISSING" if known and max(needed) not in known
                                                          else "SESSION_COVERAGE_INCOMPLETE")}
    results["gap_count"] = len(gaps)
    results["gap_examples"] = dict(list(gaps.items())[:20])
    results["status"] = "SUCCESS" if not gaps else "PARTIAL" if evidenced else "FAILED"
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--codes", help="optional comma-separated stock codes")
    parser.add_argument("--index-ids", help="optional comma-separated indexes")
    parser.add_argument("--max-batches", type=int, help="cap history requests, preserving completed progress")
    args = parser.parse_args(argv)
    settings = load_settings()
    store = Store(settings.database_url)
    try:
        store.migrate()
        ids = lambda value: sorted({item.strip().upper() for item in value.split(",") if item.strip()})
        result = refresh_daily(settings, store, start=args.start, end=args.end,
                               codes=ids(args.codes) if args.codes is not None else None,
                               index_ids=ids(args.index_ids) if args.index_ids is not None else None,
                               max_batches=args.max_batches)
    except (FuyaoError, ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"status": "FAILED", "error": str(exc)}, ensure_ascii=False))
        return 2
    finally:
        store.close()
    print(json.dumps(result, ensure_ascii=False))
    return {"SUCCESS": 0, "PARTIAL": 3, "FAILED": 2}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
