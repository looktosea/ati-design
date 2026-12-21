"""Read point-in-time inputs from the existing archive and verified external records."""
from collections import defaultdict
from datetime import datetime, time, timedelta
import hashlib
import json
from pathlib import Path
from math import isfinite
from statistics import mean

from ..adapters.fuyao import _items
from .asof import SHANGHAI, complete_bars, eligible, timestamp
from .intraday_collector import DEFAULT_BENCHMARK, quote_point

MINIMUM_DAILY_HISTORY = 250
MINIMUM_COVERAGE = .95
FRESH_QUOTE_SECONDS = 300
FRAMES = {"1m": 1, "5m": 5, "15m": 15, "60m": 60}


def _date_time(day, clock):
    return datetime.combine(day, clock, SHANGHAI)


def _recent_points(conn, cutoff):
    day = cutoff.astimezone(SHANGHAI).date()
    start = _date_time(day, time(13, 55)).isoformat()
    start_utc = timestamp(start).isoformat()
    points = {"STOCK": defaultdict(dict), "INDEX": defaultdict(dict)}
    sources, issues = set(), set()
    capture_meta = defaultdict(lambda: {"totals": set(), "symbols": set(), "event": ""})
    captures = conn.execute("""
       SELECT c.*, b.raw_uri, b.content_sha256, b.source_name
       FROM picker_capture c JOIN source_batch b ON b.batch_id = c.source_batch_id
       WHERE c.scheduled_at >= ? AND c.scheduled_at <= ? ORDER BY c.event_time, c.received_at
    """, (start_utc, cutoff.isoformat()))
    for row in captures:
        evidence = dict(row)
        if not eligible(evidence, cutoff):
            continue
        try:
            content = Path(row["raw_uri"]).read_bytes()
            if hashlib.sha256(content).hexdigest() != row["content_sha256"]:
                raise ValueError("Digest mismatch")
            payload = json.loads(content)
        except (OSError, ValueError):
            issues.add("CAPTURE_ARCHIVE_UNAVAILABLE")
            continue
        sources.add(row["source_batch_id"])
        target = points[row["kind"]]
        meta = capture_meta[row["capture_id"]] if row["kind"] == "STOCK" else None
        if meta is not None and row["expected_count"] is not None:
            meta["totals"].add(row["expected_count"])
            meta["event"] = max(meta["event"], timestamp(row["event_time"]).isoformat())
        for quote in _items(payload.get("data")):
            if not isinstance(quote, dict):
                continue
            sid = quote.get("thscode") or quote.get("security_id") or quote.get("index_id")
            if not sid:
                continue
            point = quote_point(quote, row["source_name"], row["source_batch_id"],
                                timestamp(row["event_time"]), row["received_at"])
            if point and eligible(point, cutoff):
                point["scheduled_at"] = row["scheduled_at"]
                target[sid][point["event_time"]] = point
                if meta is not None:
                    meta["symbols"].add(sid)
    for table, kind, id_col in [("quote_snapshot", "STOCK", "security_id"),
                               ("index_quote_snapshot", "INDEX", "index_id")]:
        target = points[kind]
        rows = conn.execute(f"""
            SELECT q.*, b.source_name AS batch_source, b.source_timestamp, b.received_at
            FROM {table} q JOIN source_batch b ON b.batch_id = q.source_batch_id JOIN (
                 SELECT batch_id AS source_batch_id FROM source_batch
                 WHERE received_at >= ? AND received_at <= ? AND status = 'SUCCESS'
            ) recent ON recent.source_batch_id = q.source_batch_id
            WHERE q.status = 'VALID'
        """, (start_utc, cutoff.isoformat()))
        for row in rows:
            record = dict(row)
            # Older writers reused one page's time or receipt when the source timestamp was missing.
            # The batch timestamp records what the provider actually supplied.
            if not row["source_timestamp"]:
                continue
            point = quote_point(record, row["batch_source"], row["source_batch_id"],
                                timestamp(row["source_timestamp"]), row["received_at"])
            if point and eligible(point, cutoff):
                target[row[id_col]].setdefault(point["event_time"], point)
                sources.add(row["source_batch_id"])
    rows = conn.execute("""
        SELECT * FROM picker_quote WHERE event_time >= ? AND event_time <= ?
        ORDER BY event_time, received_at, source
    """, (start_utc, cutoff.isoformat()))
    for row in rows:
        quote = json.loads(row["payload_json"])
        if eligible(quote, cutoff):
            target = points["INDEX" if quote.get("kind") == "INDEX" else "STOCK"]
            target[row["security_id"]][quote["event_time"]] = quote
    verified = [(meta["event"], capture_id, meta["symbols"]) for capture_id, meta in capture_meta.items()
                if len(meta["totals"]) == 1 and len(meta["symbols"]) == next(iter(meta["totals"]))
                and meta["event"] and cutoff - timestamp(meta["event"]) <= timedelta(seconds=FRESH_QUOTE_SECONDS)]
    verified_symbols = max(verified, key=lambda item: item[:2])[2] if verified else None
    return points, sources, issues, verified_symbols


def _identities(conn, cutoff):
    rows = conn.execute("""
        SELECT m.*, b.received_at, b.source_name AS source
        FROM security_master_snapshot m JOIN source_batch b ON b.batch_id = m.source_batch_id
        WHERE julianday(m.valid_from) <= julianday(?) AND julianday(b.received_at) <= julianday(?)
        ORDER BY julianday(m.valid_from), julianday(b.received_at), m.snapshot_version
    """, (cutoff.isoformat(), cutoff.isoformat()))
    stocks = {}
    for row in rows:
        record = dict(row)
        record["event_time"] = record["valid_from"]
        # The legacy master valid_from is a snapshot assembly timestamp, not an exchange event.
        record["received_at"] = max(timestamp(record["valid_from"]), timestamp(record["received_at"])).isoformat()
        if eligible(record, cutoff):
            stocks[row["security_id"]] = record
    rows = conn.execute("""
        SELECT * FROM picker_identity WHERE valid_from <= ? AND received_at <= ?
        ORDER BY valid_from, received_at, source
    """, (cutoff.isoformat(), cutoff.isoformat()))
    for row in rows:
        record = json.loads(row["payload_json"])
        if not eligible(record, cutoff):
            continue
        existing = stocks.get(row["security_id"])
        if not existing or timestamp(record["valid_from"]) >= timestamp(existing["valid_from"]):
            stocks[row["security_id"]] = record
    return {sid: record for sid, record in stocks.items()
            if not record.get("valid_to") or timestamp(record["valid_to"]) > cutoff}


def _memberships(conn, cutoff):
    rows = conn.execute("""
       SELECT s.security_id, s.index_id, s.source_batch_id, m.source_batch_id AS master_batch
       FROM index_membership_snapshot s
       JOIN index_master m ON m.index_id = s.index_id
       JOIN source_batch sb ON sb.batch_id = s.source_batch_id
       JOIN source_batch mb ON mb.batch_id = m.source_batch_id
       WHERE m.kind = 'industry' AND
         julianday(s.valid_from) <= julianday(?) AND julianday(sb.received_at) <= julianday(?) AND
         julianday(m.valid_from) <= julianday(?) AND julianday(mb.received_at) <= julianday(?) AND
         (s.valid_to IS NULL OR julianday(s.valid_to) > julianday(?)) AND
         (m.valid_to IS NULL OR julianday(m.valid_to) > julianday(?))
       ORDER BY julianday(s.valid_from), s.index_id
    """, (cutoff.isoformat(),) * 6)
    memberships = defaultdict(set)
    sources = set()
    for row in rows:
        memberships[row["security_id"]].add(row["index_id"])
        sources.update((row["source_batch_id"], row["master_batch"]))
    # Multiple currently valid memberships lack a provider-designated primary industry.
    return {sid: next(iter(ids)) for sid, ids in memberships.items() if len(ids) == 1}, sources


def _legacy_daily(conn, sid, day, cutoff, is_index):
    table, id_col = ("index_daily_bar", "index_id") if is_index else ("daily_bar", "security_id")
    rows = conn.execute(f"""
       SELECT h.*, b.source_name, b.received_at
       FROM {table} h JOIN source_batch b ON b.batch_id = h.source_batch_id
       WHERE h.{id_col} = ? AND h.trade_date < ? AND h.trade_date >= ? AND
         julianday(b.received_at) <= julianday(?) AND b.status = 'SUCCESS'
       ORDER BY h.trade_date, b.received_at
    """, (sid, day.isoformat(), (day - timedelta(days=550)).isoformat(), cutoff.isoformat()))
    for row in rows:
        record = dict(row)
        trade_day = datetime.fromisoformat(row["trade_date"]).date()
        start, end = (_date_time(trade_day, clock).isoformat() for clock in (time(9, 30), time(15)))
        kind = row["price_version"].split("-", 1)[0].upper()
        if kind not in {"RAW", "FORWARD", "BACKWARD"}:
            continue
        record.update(bar_start=start, bar_end=end, event_time=end, decision_cutoff=cutoff.isoformat(),
                      source=row["source_name"], is_complete=True, price_basis=kind)
        yield record


def _bars(conn, sid, day, cutoff, *, is_index=False):
    rows = conn.execute("""
        SELECT * FROM picker_bar WHERE security_id = ? AND bar_start >= ? AND bar_start <= ?
        ORDER BY bar_start, received_at, source
    """, (sid, timestamp(_date_time(day - timedelta(days=550), time.min)).isoformat(), cutoff.isoformat()))
    daily = defaultdict(dict)
    frames = defaultdict(dict)
    for bar in complete_bars(_legacy_daily(conn, sid, day, cutoff, is_index), cutoff):
        if _ohlc(bar):
            daily[bar["price_basis"]][bar["trade_date"]] = bar
    for row in rows:
        bar = json.loads(row["payload_json"])
        if not complete_bars([bar], cutoff) or not _ohlc(bar):
            continue
        start = timestamp(bar["bar_start"]).astimezone(SHANGHAI)
        if row["timeframe"] == "1d" and start.date() < day:
            daily[row["price_basis"]][start.date().isoformat()] = bar
        if row["timeframe"] in FRAMES and row["price_basis"] == "RAW" and start.date() >= day - timedelta(days=60):
            frames[row["timeframe"]][timestamp(bar["bar_start"])] = bar
    basis = max(daily, key=lambda key: (len(daily[key]), key == "RAW", key == "FORWARD"), default=None)
    history = [bar for _, bar in sorted(daily[basis].items())][-MINIMUM_DAILY_HISTORY:] if basis else []
    _aggregate(frames["1m"], frames["5m"], 1, 5)
    _aggregate(frames["5m"], frames["15m"], 5, 15)
    _aggregate(frames["5m"], frames["60m"], 5, 60)
    return {"daily": history, "daily_price_basis": basis, **{
        f"bars_{frame}": [bar for _, bar in sorted(frames[frame].items())]
        for frame in ("5m", "15m", "60m")
    }}


def _ohlc(bar):
    o, h, l, c = (bar.get(key) for key in ("open", "high", "low", "close"))
    return all(type(v) in (int, float) and 0 < v and isfinite(v) for v in (o, h, l, c)) and l <= min(o, c) <= max(o, c) <= h


def _aggregate(samples, target, base, size):
    if not samples:
        return
    for first in samples:
        local = first.astimezone(SHANGHAI)
        session = next((start for start, end in ((time(9, 30), time(11, 30)), (time(13), time(15)))
                        if start <= local.time() < end), None)
        if session is None or (local.hour * 60 + local.minute - session.hour * 60 - session.minute) % size:
            continue
        if first in target:
            continue
        group = [samples.get(first + timedelta(minutes=offset)) for offset in range(0, size, base)]
        if any(bar is None for bar in group) or len({bar["source"] for bar in group}) != 1:
            continue
        last = group[-1]
        if any(timestamp(bar["bar_end"]) - timestamp(bar["bar_start"]) != timedelta(minutes=base) for bar in group):
            continue
        target[first] = {**last, "open": group[0]["open"], "high": max(bar["high"] for bar in group),
                         "low": min(bar["low"] for bar in group), "bar_start": first.isoformat(),
                         "event_time": max(timestamp(bar["event_time"]) for bar in group).isoformat(),
                         "received_at": max(timestamp(bar["received_at"]) for bar in group).isoformat(),
                         "decision_cutoff": max(timestamp(bar["decision_cutoff"]) for bar in group).isoformat(),
                         "timeframe": f"{size}m", **{
                             key: sum(bar[key] for bar in group) if all(bar.get(key) is not None for bar in group) else None
                             for key in ("volume_shares", "turnover_cny")
                         }}


def _last(points, cutoff):
    if not points:
        return {}
    newest = points[max(points)]
    return newest if cutoff - timestamp(newest["event_time"]) <= timedelta(seconds=FRESH_QUOTE_SECONDS) else {}


def _listed_date(identity):
    return identity.get("listed_date") or identity.get("list_date")


def _needs_history(identity, sessions):
    listed = _listed_date(identity)
    return min(len(sessions), sum(day >= listed[:10] for day in sessions)) if isinstance(listed, str) and listed else len(sessions)


class SecurityInputs:
    """Stream one security's history at a time, retaining shared industry series only."""
    def __init__(self, conn, cutoff, identities, memberships, points, sessions):
        self.conn = conn
        self.cutoff = cutoff
        self.day = cutoff.astimezone(SHANGHAI).date()
        self.identities = identities
        self.memberships = memberships
        self.points = points
        self.sessions = sessions

    def __len__(self):
        return len(self.identities)

    def __iter__(self):
        sectors = {}
        for sid, identity in sorted(self.identities.items()):
            equity_points = self.points["STOCK"].get(sid, {})
            quote = _last(equity_points, self.cutoff)
            industry = identity.get("industry") or self.memberships.get(sid)
            industry_id = identity.get("industry_index_id") or (industry if industry in self.points["INDEX"] else self.memberships.get(sid))
            index_points = self.points["INDEX"].get(industry_id, {})
            if industry_id and industry_id not in sectors:
                sectors[industry_id] = _bars(self.conn, industry_id, self.day, self.cutoff, is_index=True)
            sector = sectors.get(industry_id, {})
            history = _bars(self.conn, sid, self.day, self.cutoff)
            identity = dict(identity)
            observed_today = timestamp(identity["valid_from"]).astimezone(SHANGHAI).date() == self.day
            for key in ("trade_status", "limit_up", "limit_down"):
                if not observed_today:
                    identity.pop(key, None)
            for key in ("trade_status", "risk_status", "is_st", "limit_up", "limit_down"):
                if quote.get(key) is not None:
                    identity[key] = quote[key]
            if identity.get("is_st") is not None:
                identity["is_st"] = bool(identity["is_st"])
            yield {
                **identity, **history, "security_id": sid, "listed_date": _listed_date(identity),
                "trade_status": identity.get("trade_status") or "UNKNOWN",
                "risk_status": identity.get("risk_status") or "UNKNOWN", "industry": industry,
                "quote": quote, "quote_points": [equity_points[key] for key in sorted(equity_points)],
                "industry_quote": _last(index_points, self.cutoff),
                "industry_quote_points": [index_points[key] for key in sorted(index_points)],
                "industry_daily": sector.get("daily", []), "industry_bars_5m": sector.get("bars_5m", []),
                "industry_bars_15m": sector.get("bars_15m", []),
            }


def _daily_counts(conn, cutoff, sessions):
    if not sessions:
        return {}, set()
    start, end = sessions[0], sessions[-1]
    rows = conn.execute(f"""
        SELECT d.security_id, d.price_version, COUNT(DISTINCT d.trade_date) AS quantity,
               GROUP_CONCAT(DISTINCT d.source_batch_id) AS sources
        FROM daily_bar d JOIN source_batch b ON b.batch_id = d.source_batch_id
        WHERE d.trade_date BETWEEN ? AND ? AND julianday(b.received_at) <= julianday(?)
          AND d.trade_date IN ({','.join('?' for _ in sessions)})
          AND b.status = 'SUCCESS' AND d.open > 0 AND d.close > 0
          AND d.high >= MAX(d.open,d.close) AND d.low <= MIN(d.open,d.close) AND d.low > 0
        GROUP BY d.security_id, d.price_version
    """, (start, end, cutoff.isoformat(), *sessions))
    counts = defaultdict(int)
    sources = set()
    for row in rows:
        counts[row["security_id"]] = max(counts[row["security_id"]], row["quantity"])
        sources.update(row["sources"].split(","))
    starts = [timestamp(_date_time(datetime.fromisoformat(session).date(), time(9, 30))).isoformat()
              for session in sessions]
    rows = conn.execute(f"""
        SELECT security_id, price_basis, COUNT(DISTINCT bar_start) AS quantity
        FROM picker_bar
        WHERE timeframe = '1d' AND bar_start IN ({','.join('?' for _ in starts)})
          AND received_at <= ? AND event_time <= ? AND decision_cutoff <= ? AND is_complete = 1
        GROUP BY security_id, price_basis
    """, (*starts, cutoff.isoformat(), cutoff.isoformat(), cutoff.isoformat()))
    for row in rows:
        counts[row["security_id"]] = max(counts[row["security_id"]], row["quantity"])
    return counts, sources


def build_snapshot(store, decision_cutoff, *, mode="REPLAY", scope_id=None):
    conn = store.conn
    cutoff = timestamp(decision_cutoff)
    local_day = cutoff.astimezone(SHANGHAI).date()
    trade_date = local_day.isoformat()
    explicit_scope = scope_id or "ALL_A_SHARES"
    points, batch_ids, reasons, verified_symbols = _recent_points(conn, cutoff)
    identities = _identities(conn, cutoff)
    if explicit_scope != "ALL_A_SHARES":
        identities = {sid: row for sid, row in identities.items() if row.get("scope_id") == explicit_scope}
    elif verified_symbols:
        identities = {sid: row for sid, row in identities.items() if sid in verified_symbols}
    memberships, membership_sources = _memberships(conn, cutoff)
    batch_ids.update(membership_sources)
    batch_ids.update(row["source_batch_id"] for row in identities.values() if row.get("source_batch_id"))
    calendar = conn.execute("""
        SELECT c.trade_date, c.source_batch_id FROM trading_calendar c
        LEFT JOIN source_batch b ON b.batch_id = c.source_batch_id
        WHERE c.trade_date <= ? AND c.is_trading_day = 1
          AND (c.source_batch_id IS NULL OR julianday(b.received_at) <= julianday(?))
        ORDER BY c.trade_date DESC LIMIT ?
    """, (trade_date, cutoff.isoformat(), MINIMUM_DAILY_HISTORY + 1)).fetchall()
    sessions = sorted(row["trade_date"] for row in calendar if row["trade_date"] < trade_date)[-MINIMUM_DAILY_HISTORY:]
    batch_ids.update(row["source_batch_id"] for row in calendar if row["source_batch_id"])
    if not calendar or calendar[0]["trade_date"] != trade_date:
        reasons.add("NON_TRADING_DAY_OR_CALENDAR_MISSING")
    if len(sessions) < MINIMUM_DAILY_HISTORY:
        reasons.add("INSUFFICIENT_CALENDAR_HISTORY")
    counts, daily_sources = _daily_counts(conn, cutoff, sessions)
    batch_ids.update(daily_sources)
    current_quotes = {sid: mark for sid in identities if
                      (mark := _last(points["STOCK"].get(sid, {}), cutoff)).get("last_price")}
    expected = len(verified_symbols or ()) if explicit_scope == "ALL_A_SHARES" else len(identities)
    history_ready = sum(bool(required := _needs_history(row, sessions)) and counts.get(sid, 0) >= required
                        for sid, row in identities.items())
    if not identities:
        reasons.add("UNIVERSE_MISSING")
    if expected and len(current_quotes) / expected < MINIMUM_COVERAGE:
        reasons.add("INSUFFICIENT_FRESH_QUOTES")
    if not expected or history_ready / expected < MINIMUM_COVERAGE:
        reasons.add("INSUFFICIENT_DAILY_COVERAGE")
    if not current_quotes:
        reasons.add("NO_FRESH_QUOTES")
    if explicit_scope == "ALL_A_SHARES":
        exchanges = {row.get("exchange") for row in identities.values()}
        if not verified_symbols or not {"SH", "SZ", "BJ"}.issubset(exchanges):
            reasons.add("FULL_MARKET_SCOPE_UNVERIFIED")
    market_points = points["INDEX"].get(DEFAULT_BENCHMARK, {})
    breadth = [row["last_price"] > row["prev_close"] for row in current_quotes.values()
               if isinstance(row.get("prev_close"), (float, int)) and row["prev_close"] > 0]
    market = _bars(conn, DEFAULT_BENCHMARK, local_day, cutoff, is_index=True)
    market.update(quote=_last(market_points, cutoff), breadth=mean(breadth) if breadth else None,
                  quote_points=[market_points[key] for key in sorted(market_points)])
    quality = {"status": "BLOCKED" if reasons else "VALID", "reasons": sorted(reasons),
               "universe_size": len(identities), "expected_equities": expected,
               "fresh_quote_count": len(current_quotes), "daily_ready_count": history_ready,
               "minimum_daily_sessions": MINIMUM_DAILY_HISTORY, "minimum_coverage": MINIMUM_COVERAGE}
    return {"decision_cutoff": cutoff.isoformat(), "mode": mode, "scope_id": explicit_scope,
            "universe_scope": explicit_scope, "quality": quality, "source_batch_ids": sorted(batch_ids),
            "market": market, "securities": SecurityInputs(conn, cutoff, identities, memberships, points, sessions)}
