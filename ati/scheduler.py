"""Capture actual observations before each cutoff and run the four-strategy picker."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

from .data.asof import timestamp
from .data.intraday_collector import collect_intraday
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


def _previous_job(store, key):
    return store.conn.execute("SELECT job_run_id, status FROM job_run WHERE idempotency_key=?", (key,)).fetchone()


def run_due(settings, store, now=None):
    """The systemd timer calls this once per minute. Past captures keep their original receipt."""
    actual_now = datetime.now(timezone.utc)
    now = timestamp(now) if now is not None else actual_now
    local = now.astimezone(settings.timezone)
    trade_date = local.date().isoformat()
    results = []
    open_day = _calendar_is_open(store, trade_date)
    slot = _capture_slot(local)
    # A replay or delayed timer invocation cannot request an old observation from a live endpoint.
    if open_day and slot and abs(actual_now - now) < timedelta(seconds=60):
        key = f"picker-capture:{timestamp(slot).isoformat()}"
        if not _previous_job(store, key):
            job_id, _ = store.begin_job("picker_capture", key)
            try:
                collection = collect_intraday(settings, store, slot)
            except Exception as exc:
                collection = {"status": "FAILED", "error_code": type(exc).__name__}
            store.finish_job(job_id, collection["status"], collection)
            results.append({**collection, "job_run_id": job_id, "job": "picker_capture"})

    if not open_day:
        return results
    for cutoff_local in due_cutoffs(settings, now):
        cutoff = timestamp(cutoff_local).isoformat()
        key = f"picker-signal:{cutoff}"
        previous = _previous_job(store, key)
        if previous and previous["status"] != "FAILED":
            continue
        timing_status, late_seconds = cutoff_timing(cutoff_local, local, settings.max_backfill_minutes)
        job_id, maybe_run = store.begin_job("scheduled_picker", key)
        if not maybe_run:
            continue
        result = {"job_run_id": job_id, "trade_date": trade_date, "cutoff": cutoff,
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
