"""Capture actual observations before each cutoff and run the four-strategy picker."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import sqlite3

from .data.asof import timestamp
from .data.intraday_collector import collect_intraday
from .data.sse_risk import capture_sse_risk
from .picker import run_picker


def due_cutoffs(settings, now=None):
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(settings.timezone)
    return [datetime.combine(local.date(), t, settings.timezone)
            for t in settings.signal_times if t <= local.timetz().replace(tzinfo=None)]


def _calendar_is_open(store, trade_date):
    row = store.conn.execute("SELECT is_trading_day FROM trading_calendar WHERE trade_date=?", (trade_date,)).fetchone()
    return bool(row and row[0])


def cutoff_timing(cutoff_local, now_local, max_backfill_minutes):
    late_seconds = max(0, (now_local - cutoff_local).total_seconds())
    timing_status = "ON_TIME" if late_seconds == 0 else ("LATE" if late_seconds <= max_backfill_minutes * 60 else "MISSED")
    return timing_status, late_seconds


def _capture_slot(local):
    start = datetime.combine(local.date(), time(14), local.tzinfo)
    offset = int((local - start).total_seconds() // 60)
    if offset == 0:
        return start
    if offset in range(4, 50, 5):
        return start + timedelta(minutes=offset + 1)
    return None


def _claim_job(store, job, key, *, retry_failed=False):
    """Claim a business key atomically across the combined and split services."""
    job_id = "job-" + sha256(key.encode()).hexdigest()

    def claim():
        row = store.conn.execute("""
            INSERT INTO job_run (job_run_id,idempotency_key,job_name,status,started_at,coverage_json)
            VALUES (?, ?, ?, 'RUNNING', ?, '{}')
            ON CONFLICT(idempotency_key) DO UPDATE SET
                status='RUNNING', started_at=excluded.started_at, finished_at=NULL,
                coverage_json='{}', error_code=NULL, error_message=NULL
            WHERE ? AND job_run.status='FAILED'
        """, (job_id, key, job, datetime.now(timezone.utc).isoformat(), retry_failed))
        return job_id if row.rowcount else None

    return store.write(claim)


def _attempt_capture(settings, store, local):
    slot = _capture_slot(local)
    if slot is None or slot != _capture_slot(datetime.now(settings.timezone)):
        return []
    scheduled = timestamp(slot).isoformat()
    key = f"picker-capture:{scheduled}"
    job = "picker_capture"
    if store.conn.execute("SELECT 1 FROM job_run WHERE idempotency_key=?", (key,)).fetchone():
        return []
    job_id = _claim_job(store, job, key)
    if not job_id:
        return []
    if slot != _capture_slot(datetime.now(settings.timezone)):
        collection = {"status": "MISSED", "reason": "CAPTURE_MINUTE_EXPIRED"}
    else:
        try:
            collection = collect_intraday(settings, store, slot)
        except Exception as exc:
            collection = {"status": "FAILED", "error_code": type(exc).__name__}
    result = {**collection, "job_run_id": job_id, "job": job, "scheduled_at": scheduled}
    store.finish_job(job_id, result["status"], result)
    return [result]


def _attempt_exchange_risk(settings, store, local):
    # Stagger the public feeds across existing quote capture slots.
    jobs = {0: "sse_risk", 24: "sse_risk", 29: "szse_halts", 39: "szse_halts", 49: "szse_halts",
            9: "bse_halts", 19: "bse_halts"}
    name = jobs.get(local.minute) if local.hour == 14 else None
    if name is None or _capture_slot(local) != _capture_slot(datetime.now(settings.timezone)):
        return []
    key = f"picker-{name}:{local.date()}:{local.minute}"
    job = f"picker_{name}"
    try:
        job_id = _claim_job(store, job, key)
    except sqlite3.Error as exc:
        return [{"status": "FAILED", "error_code": type(exc).__name__, "job": job}]
    if not job_id:
        return []
    try:
        if name == "sse_risk":
            capture = capture_sse_risk(settings, store)
        else:
            from .data.asof import SHANGHAI
            from .data.szse_bse_halt import refresh_bse_halts, refresh_szse_halts
            refresh = refresh_szse_halts if name == "szse_halts" else refresh_bse_halts
            capture = refresh(store, local.astimezone(SHANGHAI).date(), raw_dir=settings.raw_data_dir)
    except Exception as exc:
        capture = {"status": "FAILED", "error_code": type(exc).__name__}
    result = {**capture, "job_run_id": job_id, "job": job}
    try:
        store.finish_job(job_id, result["status"], result)
    except sqlite3.Error as exc:
        result["job_record_error"] = type(exc).__name__
    return [result]


def _attempt_signals(settings, store, local, *, actual_clock):
    results = []
    for cutoff_local in due_cutoffs(settings, local):
        cutoff = timestamp(cutoff_local).isoformat()
        key = f"picker-signal:{cutoff}"
        previous = store.conn.execute("SELECT status FROM job_run WHERE idempotency_key=?", (key,)).fetchone()
        if previous and previous[0] != "FAILED":
            continue
        job_id = _claim_job(store, "scheduled_picker", key, retry_failed=True)
        if not job_id:
            continue
        started = datetime.now(settings.timezone) if actual_clock else local
        timing_status, late_seconds = cutoff_timing(cutoff_local, started, settings.max_backfill_minutes)
        result = {"job_run_id": job_id, "trade_date": local.date().isoformat(), "cutoff": cutoff,
                  "timing_status": timing_status, "late_seconds": late_seconds}
        if timing_status == "MISSED":
            result.update(status="MISSED", reason="MAX_BACKFILL_WINDOW_EXCEEDED")
        else:
            try:
                publication = run_picker(store, cutoff, mode="LIVE")
                result.update(status=publication["status"], publication_id=publication["publication_id"],
                              candidates=len(publication["candidates"]), quality=publication["quality"])
            except Exception as exc:
                result.update(status="FAILED", error_code=type(exc).__name__)
        store.finish_job(job_id, result["status"], result)
        results.append(result)
    return results


def run_due(settings, store, now=None, *, capture=True, signals=True):
    """Run eligible steps. Scheduled capture uses only the current wall-clock minute."""
    local = (timestamp(now) if now is not None else datetime.now(timezone.utc)).astimezone(settings.timezone)
    if not _calendar_is_open(store, local.date().isoformat()):
        return []
    results = _attempt_capture(settings, store, local) if capture else []
    if capture and not any(row["status"] == "MISSED" for row in results):
        results.extend(_attempt_exchange_risk(settings, store, local))
    if signals:
        results.extend(_attempt_signals(settings, store, local, actual_clock=now is None))
    return results
