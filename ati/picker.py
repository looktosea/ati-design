"""Four-strategy publish and replay entry points."""
import hashlib
import json
from datetime import datetime, time, timedelta, timezone

from .data.asof import SHANGHAI, timestamp
from .data.snapshot import build_snapshot
from .strategies import load_config, run_strategies, validate_config
from .watchlist import save_run


def _source_manifest(conn, snapshot):
    cutoff = snapshot["decision_cutoff"]
    day = timestamp(cutoff).astimezone(SHANGHAI).date()
    daily_start = timestamp(datetime.combine(day - timedelta(days=550), time.min, SHANGHAI)).isoformat()
    minute_start = timestamp(datetime.combine(day - timedelta(days=60), time.min, SHANGHAI)).isoformat()
    quote_start = timestamp(datetime.combine(day, time(13, 55), SHANGHAI)).isoformat()
    if snapshot.get("mode") == "LIVE":
        # The live windows cover most retained rows. A rowid-order pass avoids
        # millions of random table reads from the timeframe/start index.
        totals = {}
        rows = conn.execute("""
            SELECT source, received_at FROM picker_bar NOT INDEXED
            WHERE ((timeframe='1d' AND bar_start BETWEEN ? AND ?)
                OR (timeframe IN ('1m','5m','15m','60m') AND bar_start BETWEEN ? AND ?))
              AND received_at <= ? AND event_time <= ? AND decision_cutoff <= ?
        """, (daily_start, cutoff, minute_start, cutoff, cutoff, cutoff, cutoff))
        for source, received_at in rows:
            total = totals.get(source)
            if total is None:
                totals[source] = [1, received_at]
            else:
                total[0] += 1
                if received_at > total[1]:
                    total[1] = received_at
        bar_counts = [[source, *totals[source]] for source in sorted(totals)]
    else:
        bar_counts = [list(row) for row in conn.execute("""
            WITH relevant AS (
                SELECT source, received_at FROM picker_bar
                WHERE timeframe='1d' AND bar_start BETWEEN ? AND ?
                  AND received_at <= ? AND event_time <= ? AND decision_cutoff <= ?
                UNION ALL
                SELECT source, received_at FROM picker_bar
                WHERE timeframe IN ('1m','5m','15m','60m') AND bar_start BETWEEN ? AND ?
                  AND received_at <= ? AND event_time <= ? AND decision_cutoff <= ?
            )
            SELECT source, COUNT(*), MAX(received_at) FROM relevant GROUP BY source ORDER BY source
        """, (daily_start, cutoff, cutoff, cutoff, cutoff, minute_start, cutoff, cutoff, cutoff, cutoff))]
    counts = {"picker_bar": bar_counts}
    counts["picker_identity"] = [list(row) for row in conn.execute("""
        SELECT source, COUNT(*), MAX(received_at) FROM picker_identity
        WHERE valid_from <= ? AND event_time <= ? AND received_at <= ?
        GROUP BY source ORDER BY source
    """, (cutoff, cutoff, cutoff))]
    counts["picker_quote"] = [list(row) for row in conn.execute("""
        SELECT source, COUNT(*), MAX(received_at) FROM picker_quote
        WHERE event_time BETWEEN ? AND ? AND received_at <= ?
        GROUP BY source ORDER BY source
    """, (quote_start, cutoff, cutoff))]
    batch_ids = snapshot["source_batch_ids"]
    provenance = hashlib.sha256()
    for batch_id in batch_ids:
        provenance.update(batch_id.encode() + b"\x00")
    return {"cutoff": cutoff, "scope": snapshot["scope_id"], "quality": snapshot["quality"],
            "source_batch_count": len(batch_ids), "provenance_hash": provenance.hexdigest(),
            "external_input_counts": counts}


def run_picker(store, decision_cutoff, *, mode="REPLAY", scope_id=None, config=None,
               calibration=(), experiments=None):
    """Evaluate the data visible by the requested cutoff and persist a compact publication."""
    cutoff = timestamp(decision_cutoff)
    if mode not in ("LIVE", "REPLAY"):
        raise ValueError("mode must be LIVE or REPLAY")
    if mode == "LIVE" and cutoff > datetime.now(timezone.utc):
        raise ValueError("LIVE cutoff must have passed")
    if scope_id is not None and not scope_id.strip():
        raise ValueError("scope cannot be empty")
    if mode == "LIVE" and scope_id not in (None, "ALL_A_SHARES"):
        raise ValueError("LIVE requires the verified full A-share universe")
    key = cutoff.isoformat(timespec="microseconds")
    old = store.conn.execute(
        "SELECT payload_json FROM recommendation_run WHERE mode = ? AND decision_cutoff = ?", (mode, key)
    ).fetchone()
    if old:
        publication = json.loads(old["payload_json"])
        if publication.get("scope_id", "ALL_A_SHARES") != (scope_id or "ALL_A_SHARES"):
            raise ValueError("cutoff already published for another scope")
        return publication
    nested = store.conn.in_transaction
    if not nested:
        store.conn.execute("BEGIN")
    try:
        inputs, result = _evaluate(store, cutoff, mode, scope_id, config, calibration, experiments)
    except BaseException:
        if not nested:
            store.conn.rollback()
        raise
    if not nested:
        store.conn.commit()
    # Releasing the read snapshot before requesting the write reservation avoids a
    # failed transaction upgrade if another ATI worker committed in the meantime.
    def publish():
        store.conn.execute("INSERT OR IGNORE INTO picker_data_snapshot VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", inputs)
        return save_run(store.conn, result, decision_cutoff=cutoff, mode=mode)

    return store.write(publish)


def _evaluate(store, cutoff, mode, scope_id, config, calibration, experiments):
    policy = load_config() if config is None else config
    validate_config(policy)
    snapshot = build_snapshot(store, cutoff, mode=mode, scope_id=scope_id)
    if mode == "LIVE":
        local = cutoff.astimezone(SHANGHAI)
        if local.strftime("%H:%M") not in policy["decision_times"] or local.second or local.microsecond:
            snapshot["quality"]["status"] = "BLOCKED"
            snapshot["quality"]["reasons"].append("OUTSIDE_DECISION_TIMES")
    manifest = _source_manifest(store.conn, snapshot)
    manifest_json = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    snapshot["data_snapshot_id"] = "snap-" + hashlib.sha256(manifest_json.encode()).hexdigest()
    # Bypass security assessment only when upstream data quality has already blocked the run.
    if snapshot["quality"]["status"] != "VALID":
        snapshot["securities"] = ()
    result = run_strategies(snapshot, policy, calibration=calibration, experiments=experiments)
    result.update({"quality": snapshot["quality"], "scope_id": snapshot["scope_id"],
                   "data_snapshot_id": snapshot["data_snapshot_id"],
                   "provenance_hash": manifest["provenance_hash"]})
    inputs = (snapshot["data_snapshot_id"], cutoff.isoformat(), mode, snapshot["scope_id"],
              snapshot["quality"]["status"], json.dumps(snapshot["quality"]["reasons"]),
              json.dumps(snapshot["source_batch_ids"]), datetime.now(timezone.utc).isoformat(),
              json.dumps(manifest))
    return inputs, result


def list_publications(store, limit=50):
    rows = store.conn.execute("SELECT payload_json FROM recommendation_run ORDER BY decision_cutoff DESC LIMIT ?", (limit,))
    return [json.loads(row["payload_json"]) for row in rows]


def get_publication(store, publication_id):
    row = store.conn.execute("SELECT payload_json FROM recommendation_run WHERE publication_id=?", (publication_id,)).fetchone()
    if row is None:
        row = store.conn.execute("SELECT payload_json FROM picker_publication WHERE publication_id=?", (publication_id,)).fetchone()
    return json.loads(row["payload_json"]) if row is not None else None
