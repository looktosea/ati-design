"""Archive publisher snapshots with observed event and actual receipt timestamps."""
from datetime import datetime, timedelta, timezone

from ..adapters.fuyao import FuyaoClient, _items, _ts
from .asof import timestamp

DEFAULT_BENCHMARK = "000985.SH"


def collect_intraday(settings, store, scheduled_at, *, index_ids=None):
    slot = timestamp(scheduled_at)
    if abs(datetime.now(timezone.utc) - slot) > timedelta(minutes=5):
        raise ValueError("capture must be requested within five minutes of the scheduled slot")
    scheduled_at = slot.isoformat()
    client = FuyaoClient(settings)
    equity_pages = client.market_snapshot_all()
    archives = []
    for envelope, batch in equity_pages:
        rows = _items(envelope.data)
        expected = envelope.data.get("total") if isinstance(envelope.data, dict) else None
        expected = int(expected) if expected is not None else None
        archives.append(("STOCK", batch, len(rows), expected))
    stock_ids = {row.get("thscode") for envelope, _ in equity_pages for row in _items(envelope.data)
                 if isinstance(row, dict) and row.get("thscode")}
    errors = {}
    if index_ids is None:
        index_ids = {DEFAULT_BENCHMARK}
        index_ids.update(row[0] for row in store.conn.execute("""
            SELECT DISTINCT m.index_id FROM index_master m
            JOIN index_membership_snapshot s ON s.index_id = m.index_id
            WHERE m.kind = 'industry'
        """))
        index_ids.update(row[0] for row in store.conn.execute("""
            WITH latest AS (
                SELECT security_id, MAX(received_at) AS received_at
                FROM picker_industry_observation WHERE received_at <= ? GROUP BY security_id
            )
            SELECT DISTINCT index_id FROM latest
            JOIN picker_industry_observation USING (security_id, received_at)
            WHERE status = 'UNIQUE'
        """, (datetime.now(timezone.utc).isoformat(),)))
    index_ids = set(index_ids)
    others = sorted(index_ids - {DEFAULT_BENCHMARK})
    # An unsupported benchmark must not discard other index observations in the request.
    groups = [[DEFAULT_BENCHMARK]] if DEFAULT_BENCHMARK in index_ids else []
    groups.extend(others[start:start + 20] for start in range(0, len(others), 20))
    for ids in groups:
        try:
            envelope, batch = client.index_snapshot(ids)
        except Exception as exc:
            errors[",".join(ids)] = type(exc).__name__
            continue
        archives.append(("INDEX", batch, len(_items(envelope.data)), len(ids)))
    capture_id = equity_pages[0][1].batch_id if equity_pages else scheduled_at
    values = []
    for kind, batch, count, expected in archives:
        canonical = store.insert_source_batch(batch, {"mode": "PICKER_CAPTURE", "rows": count})
        values.append((capture_id, kind, scheduled_at,
                       batch.source_timestamp.isoformat() if batch.source_timestamp else None,
                       batch.received_at.isoformat(), canonical, count, expected))
    with store.conn:
        store.conn.executemany("INSERT OR IGNORE INTO picker_capture VALUES (?,?,?,?,?,?,?,?)", values)
    totals = {expected for kind, _, _, expected in archives if kind == "STOCK" and expected is not None}
    complete = len(totals) == 1 and len(stock_ids) == next(iter(totals))
    return {"status": "SUCCESS" if complete and not errors else "PARTIAL",
            "capture_id": capture_id, "equities": len(stock_ids), "expected_equities": sorted(totals),
            "sources": len(archives), "index_errors": errors}


def quote_point(row, source, batch_id, event, receipt):
    """Use cumulative turnover and volume only for the session VWAP."""
    event = _ts(row.get("timestamp")) or event
    if not event:
        return None
    def pick(*keys):
        return next((row[key] for key in keys if row.get(key) is not None), None)

    volume = pick("volume_shares", "volume")
    amount = pick("turnover_cny", "turnover", "amount")
    vwap = amount / volume if isinstance(volume, (int, float)) and volume > 0 and isinstance(amount, (int, float)) and amount > 0 else None
    return {"last_price": pick("last_price", "price", "close"), "prev_close": pick("prev_close", "prev_price"),
            "open": pick("open", "open_price"), "high": pick("high", "high_price"), "low": pick("low", "low_price"),
            "volume_shares": volume, "turnover_cny": amount, "vwap": vwap,
            "trade_status": row.get("trade_status"), "is_st": row.get("is_st"), "risk_status": row.get("risk_status"),
            "limit_up": pick("limit_up", "limit_up_price"), "limit_down": pick("limit_down", "limit_down_price"),
            "event_time": timestamp(event).isoformat(), "received_at": timestamp(receipt).isoformat(),
            "source": source, "source_batch_id": batch_id}
