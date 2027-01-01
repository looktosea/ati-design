"""Read verified market observations and the formal LIVE result for one passed cutoff."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from ..config import load_settings
from ..strategies import load_config
from .asof import SHANGHAI, complete_bars, eligible, timestamp
from .intraday_collector import DEFAULT_BENCHMARK
from .snapshot import _identities, _ohlc
from .xt_equity import EQUITY, EXCHANGES, FRESHNESS, SOURCE as EQUITY_SOURCE, load_equity_evidence

WINDOW = timedelta(minutes=5)
STATUS_NAMES = ("TRADING", "SUSPENDED", "NOT_CONTINUOUS")


def _exchange_counts(codes):
    return {exchange: sum(code.endswith("." + exchange) for code in codes) for exchange in EXCHANGES}


def _publication(conn, cutoff):
    row = conn.execute("""
        SELECT publication_id, published_at, status, payload_json
        FROM recommendation_run WHERE mode='LIVE' AND decision_cutoff=?
    """, (cutoff.isoformat(timespec="microseconds"),)).fetchone()
    if row is None:
        return {"status": "NO_FORMAL_PUBLICATION"}
    payload = json.loads(row["payload_json"])
    return {**{key: row[key] for key in ("publication_id", "published_at", "status")},
            "market_state": payload.get("market_state"), "scope_id": payload.get("scope_id"),
            "quality": payload.get("quality", {}),
            "strategies": {key: value["status"] for key, value in payload.get("strategies", {}).items()}}


def _benchmark(conn, cutoff, maximum_age):
    lower = max(cutoff - maximum_age, cutoff.astimezone(SHANGHAI).replace(
        hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc))
    rows = conn.execute("""
        SELECT quote.payload_json, quote.source, batch.batch_id AS source_batch_id
        FROM picker_quote quote
        LEFT JOIN source_batch batch ON batch.batch_id=json_extract(quote.payload_json,'$.source_batch_id')
            AND batch.status='SUCCESS' AND batch.source_name=quote.source
            AND julianday(batch.received_at)<=julianday(quote.received_at)
        WHERE quote.security_id=? AND quote.event_time BETWEEN ? AND ? AND quote.received_at<=?
        ORDER BY quote.event_time DESC, quote.received_at DESC
    """, (DEFAULT_BENCHMARK, lower.isoformat(), cutoff.isoformat(), cutoff.isoformat()))
    for row in rows:
        quote = json.loads(row["payload_json"])
        if (quote.get("kind") != "INDEX" or not eligible(quote, cutoff)
                or quote.get("source_batch_id") and row["source_batch_id"] is None):
            continue
        if any(type(quote.get(key)) not in (int, float) or not 0 < quote[key] < float("inf")
               for key in ("last_price", "prev_close")):
            continue
        return {"security_id": DEFAULT_BENCHMARK, "count": 1, "source": row["source"],
                **{key: quote[key] for key in ("event_time", "received_at", "last_price", "prev_close")}}
    return {"security_id": DEFAULT_BENCHMARK, "count": 0}


def _minute_windows(conn, cutoff, universe):
    left = cutoff - 3 * WINDOW
    windows = {left + step * WINDOW: set() for step in range(3)}
    rows = conn.execute("""
        SELECT security_id,bar_start,bar_end,payload_json
        FROM picker_bar WHERE timeframe='5m' AND is_complete=1 AND price_basis='RAW'
          AND bar_start BETWEEN ? AND ? AND bar_end<=?
          AND event_time<=received_at AND received_at<=? AND decision_cutoff<=?
    """, (left.isoformat(), (cutoff - WINDOW).isoformat(), cutoff.isoformat(),
          cutoff.isoformat(), cutoff.isoformat()))
    for row in rows:
        sid = row["security_id"]
        if sid not in universe:
            continue
        start, end = timestamp(row["bar_start"]), timestamp(row["bar_end"])
        if start not in windows or end - start != WINDOW:
            continue
        bar = json.loads(row["payload_json"])
        if (complete_bars((bar,), cutoff) and _ohlc(bar)
                and timestamp(bar["bar_start"]) == start and timestamp(bar["bar_end"]) == end):
            windows[start].add(sid)
    return [
        {"start": start.astimezone(SHANGHAI).isoformat(),
         "end": (start + WINDOW).astimezone(SHANGHAI).isoformat(),
         "observed": _exchange_counts(codes)}
        for start, codes in windows.items()
    ]


def _equity_counts(conn, cutoff, universe):
    states, _, _ = load_equity_evidence(conn, cutoff)
    batches = {row[0] for row in conn.execute("""
        SELECT batch_id FROM source_batch WHERE source_name=? AND status IN ('SUCCESS','PARTIAL')
          AND received_at BETWEEN ? AND ?
    """, (EQUITY_SOURCE, (cutoff - FRESHNESS).isoformat(), cutoff.isoformat()))}
    observed = {sid: state["trade_status"] for sid, state in states.items()
                if sid in universe and state["source_batch_id"] in batches and eligible(state, cutoff)}
    return {"source": EQUITY_SOURCE, "maximum_age_seconds": int(FRESHNESS.total_seconds()),
            "observed": _exchange_counts(observed),
            "observed_by_status": {status: _exchange_counts(
                [sid for sid, value in observed.items() if value == status]) for status in STATUS_NAMES}}


def read_readiness(database_url, decision_cutoff, *, now=None, policy=None):
    cutoff = timestamp(decision_cutoff)
    current = timestamp(now) if now is not None else datetime.now(timezone.utc)
    policy = load_config() if policy is None else policy
    local = cutoff.astimezone(ZoneInfo(policy["timezone"]))
    if cutoff > current:
        raise ValueError("decision cutoff has not passed")
    if local.strftime("%H:%M") not in policy["decision_times"] or local.second or local.microsecond:
        raise ValueError("expected a configured strategy decision cutoff")
    if not database_url.startswith("sqlite:///"):
        raise ValueError("expected a sqlite:/// database URL")
    path = Path(database_url[10:]).resolve()
    if not path.is_file():
        raise ValueError("ATI database does not exist")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        universe = {code for code in _identities(conn, cutoff) if EQUITY.fullmatch(code)}
        china_cutoff = cutoff.astimezone(SHANGHAI)
        calendar = conn.execute("""
            SELECT is_trading_day FROM trading_calendar calendar
            LEFT JOIN source_batch batch ON batch.batch_id=calendar.source_batch_id
            WHERE trade_date=? AND (calendar.source_batch_id IS NULL OR
                   (batch.status='SUCCESS' AND julianday(batch.received_at)<=julianday(?)))
        """, (china_cutoff.date().isoformat(), cutoff.isoformat())).fetchone()
        return {
            "decision_cutoff": china_cutoff.isoformat(),
            "trading_day": bool(calendar[0]) if calendar else None,
            "known_a_share_identities": _exchange_counts(universe),
            "benchmark_picker_quote": _benchmark(
                conn, cutoff, timedelta(seconds=policy["maximum_quote_age_seconds"])),
            "native_5m_windows": _minute_windows(conn, cutoff, universe),
            "equity_state_evidence": _equity_counts(conn, cutoff, universe),
            "formal_live_publication": _publication(conn, cutoff),
        }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cutoff", required=True, help="ISO timestamp with an explicit UTC offset")
    args = parser.parse_args(argv)
    try:
        result = read_readiness(load_settings().database_url, args.cutoff)
    except (sqlite3.Error, ValueError) as exc:
        print(json.dumps({"status": "BLOCKED", "reason": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
