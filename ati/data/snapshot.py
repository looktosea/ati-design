"""Read point-in-time inputs from the existing archive and verified external records."""
from collections import defaultdict
from datetime import datetime, time, timedelta
from functools import lru_cache
import hashlib
import json
from pathlib import Path
from math import isfinite
from statistics import mean

from ..adapters.fuyao import _items
from .asof import SHANGHAI, complete_bars, eligible, timestamp
from .bse_reference import load_references
from .intraday_collector import DEFAULT_BENCHMARK, quote_point
from .sse_risk import load_exchange_risk
from .xt_equity import load_equity_evidence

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
        SELECT q.*, b.batch_id AS visible_batch_id
        FROM picker_quote q
        LEFT JOIN source_batch b ON b.batch_id = json_extract(q.payload_json, '$.source_batch_id')
            AND b.status = 'SUCCESS' AND b.source_name = q.source
            AND julianday(b.received_at) <= julianday(q.received_at)
        WHERE q.event_time >= ? AND q.event_time <= ?
        ORDER BY q.event_time, q.received_at, q.source
    """, (start_utc, cutoff.isoformat()))
    for row in rows:
        quote = json.loads(row["payload_json"])
        if eligible(quote, cutoff) and (not quote.get("source_batch_id") or row["visible_batch_id"]):
            if row["visible_batch_id"]:
                sources.add(row["visible_batch_id"])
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
    resolved = {sid: next(iter(ids)) for sid, ids in memberships.items() if len(ids) == 1}
    current = conn.execute("""
        WITH latest AS (
            SELECT security_id, MAX(received_at) AS received_at
            FROM picker_industry_observation WHERE received_at<=? GROUP BY security_id
        )
        SELECT observation.security_id, observation.index_id, observation.source_batch_id
        FROM latest JOIN picker_industry_observation observation USING (security_id, received_at)
    """, (cutoff.isoformat(),))
    for sid, index_id, source in current:
        sources.add(source)
        if index_id:
            resolved[sid] = index_id
        else:
            resolved.pop(sid, None)
    return resolved, sources


@lru_cache(maxsize=1024)
def _daily_interval(trade_date):
    session = datetime.fromisoformat(trade_date).date()
    return tuple(timestamp(_date_time(session, clock)).isoformat() for clock in (time(9, 30), time(15)))


def _daily_observations(conn, sid, day, cutoff, is_index):
    table, id_col = ("index_daily_bar", "index_id") if is_index else ("daily_bar", "security_id")
    lower = (day - timedelta(days=550)).isoformat()
    upper = day.isoformat()
    as_of = cutoff.isoformat()
    args = (sid, upper, lower, as_of)
    legacy = conn.execute(f"""
       SELECT h.*, b.source_name, b.received_at
       FROM {table} h JOIN source_batch b ON b.batch_id = h.source_batch_id
       WHERE h.{id_col} = ? AND h.trade_date < ? AND h.trade_date >= ?
         AND julianday(b.received_at) <= julianday(?) AND b.status = 'SUCCESS'
       ORDER BY h.trade_date, julianday(b.received_at)
    """, args)
    official = conn.execute("""
       SELECT h.*, b.source_name, 'raw' AS price_version
       FROM picker_daily_observation h JOIN source_batch b ON b.batch_id = h.source_batch_id
       WHERE h.kind = ? AND h.security_id = ? AND h.trade_date < ? AND h.trade_date >= ?
         AND h.received_at <= ?
       ORDER BY h.trade_date, h.received_at
    """, ("INDEX" if is_index else "STOCK", *args))
    for rows in (legacy, official):
        for row in rows:
            record = dict(row)
            start, end = _daily_interval(row["trade_date"])
            basis = row["price_version"].split("-", 1)[0].upper()
            receipt = row["received_at"]
            if not receipt.endswith("+00:00"):
                receipt = timestamp(receipt).isoformat()
            if basis not in {"RAW", "FORWARD", "BACKWARD"} or not end <= receipt <= as_of:
                continue
            record.update(bar_start=start, bar_end=end, event_time=end, received_at=receipt,
                          decision_cutoff=receipt, source=row["source_name"], is_complete=True, price_basis=basis)
            yield record


def _bars(conn, sid, day, cutoff, *, is_index=False):
    cutoff = timestamp(cutoff)
    daily_start = timestamp(_date_time(day - timedelta(days=550), time.min)).isoformat()
    intraday_start = timestamp(_date_time(day - timedelta(days=60), time.min)).isoformat()
    rows = conn.execute("""
        SELECT * FROM picker_bar WHERE security_id = ? AND timeframe = '1d' AND bar_start BETWEEN ? AND ?
        UNION ALL
        SELECT * FROM picker_bar WHERE security_id = ? AND timeframe IN ('1m', '5m', '15m', '60m')
          AND price_basis = 'RAW' AND bar_start BETWEEN ? AND ?
        ORDER BY bar_start, received_at, source
    """, (sid, daily_start, cutoff.isoformat(), sid, intraday_start, cutoff.isoformat()))
    daily = defaultdict(dict)
    frames = defaultdict(dict)
    for bar in _daily_observations(conn, sid, day, cutoff, is_index):
        if _ohlc(bar) and not (bar.get("volume_shares") == 0 and bar.get("turnover_cny") == 0):
            old = daily[bar["price_basis"]].get(bar["trade_date"])
            if old is None or bar["received_at"] >= old["received_at"]:
                daily[bar["price_basis"]][bar["trade_date"]] = bar
    for row in rows:
        bar = json.loads(row["payload_json"])
        if not complete_bars([bar], cutoff) or not _ohlc(bar):
            continue
        start = timestamp(bar["bar_start"]).astimezone(SHANGHAI)
        if row["timeframe"] == "1d" and start.date() < day:
            date_key = start.date().isoformat()
            old = daily[row["price_basis"]].get(date_key)
            if (not (bar.get("volume_shares") == 0 and bar.get("turnover_cny") == 0)
                    and (old is None or timestamp(bar["received_at"]) >= timestamp(old["received_at"]))):
                daily[row["price_basis"]][date_key] = bar
        if row["timeframe"] in FRAMES and row["price_basis"] == "RAW" and start.date() >= day - timedelta(days=60):
            frames[row["timeframe"]][timestamp(bar["bar_start"])] = bar
    def basis_order(basis):
        quantities = daily[basis]
        complete = len(quantities) >= MINIMUM_DAILY_HISTORY
        return complete, max(quantities), complete and basis == "RAW", len(quantities), basis == "FORWARD"

    basis = max(daily, key=basis_order, default=None)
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
    return min(MINIMUM_DAILY_HISTORY, sum(day >= listed[:10] for day in sessions)) if isinstance(listed, str) and listed else min(MINIMUM_DAILY_HISTORY, len(sessions))


def _limit_pair(record):
    lower, upper = (record.get(key) for key in ("limit_down", "limit_up"))
    if all(type(value) in (float, int) and isfinite(value) for value in (lower, upper)) and 0 < lower < upper:
        return lower, upper
    return None


def _quote_since_reference(quote, reference, day):
    try:
        event = timestamp(quote.get("event_time"))
        received = timestamp(quote.get("received_at"))
        official_event = timestamp(reference.get("event_time"))
        if event == official_event:
            is_newer = received > timestamp(reference.get("received_at"))
        else:
            is_newer = event > official_event
    except (TypeError, ValueError):
        return False
    return is_newer and event <= received and event.astimezone(SHANGHAI).date() == day


def _risk_inputs(identity, quote, day, official=None, reference=None, xt_state=None, xt_band=None):
    values = {}
    observed_today = timestamp(identity["valid_from"]).astimezone(SHANGHAI).date() == day
    for key in ("trade_status", "risk_status", "is_st"):
        value = quote.get(key)
        if value is None and (observed_today or key in {"risk_status", "is_st"}):
            value = identity.get(key)
        values[key] = value
    if xt_state and values["trade_status"] != "SUSPENDED":
        values["trade_status"] = xt_state["trade_status"]
    if official:
        if official.get("trade_status") == "SUSPENDED":
            values["trade_status"] = "SUSPENDED"
        if official.get("is_st"):
            values["is_st"] = True
        if official.get("risk_status") and values["risk_status"] not in ("FRAUD", "ILLEGAL"):
            values["risk_status"] = official["risk_status"]
    quoted_pair = _limit_pair(quote)
    reference_pair = _limit_pair(reference or {})
    explicit_unrestricted = reference and reference.get("limit_status") == "NO_BILATERAL_LIMIT"
    if (reference_pair or explicit_unrestricted) and not (
            quoted_pair and _quote_since_reference(quote, reference, day)):
        limits = reference_pair
    elif quoted_pair:
        limits = quoted_pair
    else:
        limits = _limit_pair(xt_band or {}) or (_limit_pair(identity) if observed_today else None)
    lower, upper = limits or (None, None)
    values.update(limit_down=lower, limit_up=upper)
    return values


def _industry_id(sid, identity, memberships, industry_points):
    industry = identity.get("industry")
    return identity.get("industry_index_id") or (
        industry if industry in industry_points else memberships.get(sid)
    )


def _context_coverage(identities, quotes, memberships, index_points, market, day, cutoff,
                      official_risks, references, xt_states, xt_bands):
    trade_status = limit_prices = risk_reviews = industry_links = industry_quotes = 0
    for sid, identity in identities.items():
        values = _risk_inputs(identity, quotes.get(sid, {}), day, official_risks.get(sid), references.get(sid),
                              xt_states.get(sid), xt_bands.get(sid))
        if values["trade_status"] not in (None, "", "UNKNOWN") and values["is_st"] in (True, False):
            trade_status += 1
        lower, upper = values["limit_down"], values["limit_up"]
        if lower is not None and upper is not None:
            limit_prices += 1
        risk_status = values["risk_status"]
        if isinstance(risk_status, str) and risk_status in {
            "LOW", "MEDIUM", "CLEAR", "HIGH", "DELISTING", "FRAUD",
            "ILLEGAL", "DETERIORATION", "DELISTING_RISK", "BLOCKED",
        }:
            risk_reviews += 1
        industry = _industry_id(sid, identity, memberships, index_points)
        if industry:
            industry_links += 1
            if _last(index_points.get(industry, {}), cutoff).get("last_price"):
                industry_quotes += 1
    benchmark_quote = int(bool(market["quote"].get("last_price")))
    benchmark_daily = len(market["daily"])
    context_reasons = [
        reason for reason, actual in (
            ("TRADE_STATUS_UNAVAILABLE", trade_status),
            ("LIMIT_PRICES_UNAVAILABLE", limit_prices),
            ("VERIFIED_RISK_REVIEW_UNAVAILABLE", risk_reviews),
            ("INDUSTRY_LINK_UNAVAILABLE", industry_links),
            ("INDUSTRY_QUOTE_UNAVAILABLE", industry_quotes),
            ("BENCHMARK_QUOTE_UNAVAILABLE", benchmark_quote),
            ("BENCHMARK_HISTORY_UNAVAILABLE", benchmark_daily),
        ) if not actual
    ]
    return {
        "trade_status_count": trade_status,
        "limit_prices_count": limit_prices,
        "risk_review_count": risk_reviews,
        "xt_equity_state_count": sum(sid in xt_states for sid in identities),
        "xt_equity_limit_count": sum(sid in xt_bands for sid in identities),
        "official_exchange_risk_count": sum(sid in official_risks for sid in identities),
        "official_bse_limit_count": sum(
            sid in identities and _limit_pair(row) is not None
            for sid, row in references.items()
        ),
        "industry_membership_count": industry_links,
        "industry_quote_count": industry_quotes,
        "benchmark_quote_count": benchmark_quote,
        "benchmark_daily_count": benchmark_daily,
        "context_reasons": context_reasons,
    }


class SecurityInputs:
    """Stream one security's history at a time, retaining shared industry series only."""
    def __init__(self, conn, cutoff, identities, memberships, points, sessions, official_risks=None, references=None,
                 xt_states=None, xt_bands=None):
        self.conn = conn
        self.cutoff = cutoff
        self.day = cutoff.astimezone(SHANGHAI).date()
        self.identities = identities
        self.memberships = memberships
        self.points = points
        self.sessions = sessions
        self.official_risks = official_risks or {}
        self.references = references or {}
        self.xt_states = xt_states or {}
        self.xt_bands = xt_bands or {}

    def __len__(self):
        return len(self.identities)

    def __iter__(self):
        sectors = {}
        for sid, identity in sorted(self.identities.items()):
            equity_points = self.points["STOCK"].get(sid, {})
            quote = _last(equity_points, self.cutoff)
            industry = identity.get("industry") or self.memberships.get(sid)
            industry_id = _industry_id(sid, identity, self.memberships, self.points["INDEX"])
            index_points = self.points["INDEX"].get(industry_id, {})
            if industry_id and industry_id not in sectors:
                sectors[industry_id] = _bars(self.conn, industry_id, self.day, self.cutoff, is_index=True)
            sector = sectors.get(industry_id, {})
            history = _bars(self.conn, sid, self.day, self.cutoff)
            risk = _risk_inputs(identity, quote, self.day, self.official_risks.get(sid), self.references.get(sid),
                                self.xt_states.get(sid), self.xt_bands.get(sid))
            identity = {**identity, **risk}
            for key, value in risk.items():
                if value is None:
                    identity.pop(key, None)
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
    as_of = timestamp(cutoff).isoformat()
    params = (start, end, as_of, start, end, as_of,
              timestamp(_date_time(datetime.fromisoformat(start).date(), time(9, 30))).isoformat(),
              timestamp(_date_time(datetime.fromisoformat(end).date(), time(9, 30))).isoformat(),
              as_of, as_of, as_of, start, end, as_of)
    rows = conn.execute("""
        WITH evidenced AS (
            SELECT h.security_id, CASE
                WHEN h.price_version LIKE 'raw-%' THEN 'RAW'
                WHEN h.price_version LIKE 'forward-%' THEN 'FORWARD'
                WHEN h.price_version LIKE 'backward-%' THEN 'BACKWARD' END AS basis,
                h.trade_date, h.source_batch_id
            FROM daily_bar h JOIN source_batch b ON b.batch_id = h.source_batch_id
            WHERE h.trade_date BETWEEN ? AND ? AND julianday(b.received_at) <= julianday(?) AND b.status='SUCCESS'
              AND julianday(b.received_at) >= julianday(h.trade_date || 'T07:00:00Z')
              AND h.open > 0 AND h.close > 0 AND h.low > 0
              AND h.high >= MAX(h.open,h.close) AND h.low <= MIN(h.open,h.close)
              AND NOT (COALESCE(h.volume_shares,-1)=0 AND COALESCE(h.turnover_cny,-1)=0)
            UNION ALL
            SELECT security_id, 'RAW', trade_date, source_batch_id
            FROM picker_daily_observation
            WHERE kind='STOCK' AND trade_date BETWEEN ? AND ? AND received_at <= ?
            UNION ALL
            SELECT security_id, price_basis, substr(bar_start,1,10), NULL
            FROM picker_bar
            WHERE timeframe='1d' AND bar_start BETWEEN ? AND ?
              AND received_at <= ? AND event_time <= ? AND decision_cutoff <= ? AND is_complete=1
              AND julianday(bar_end) <= julianday(event_time)
              AND NOT (COALESCE(json_extract(payload_json,'$.volume_shares'),-1)=0
                       AND COALESCE(json_extract(payload_json,'$.turnover_cny'),-1)=0)
        )
        SELECT e.security_id, e.basis, COUNT(DISTINCT e.trade_date) AS quantity,
               MAX(e.trade_date) AS latest, GROUP_CONCAT(DISTINCT e.source_batch_id) AS sources
        FROM evidenced e JOIN trading_calendar c ON c.trade_date=e.trade_date AND c.is_trading_day=1
        LEFT JOIN source_batch cb ON cb.batch_id=c.source_batch_id
        WHERE e.trade_date BETWEEN ? AND ? AND e.basis IS NOT NULL
          AND (cb.batch_id IS NULL OR cb.received_at <= ?)
        GROUP BY e.security_id, e.basis
    """, params)
    counts = defaultdict(dict)
    sources = set()
    for row in rows:
        counts[row["security_id"]][row["basis"]] = (row["quantity"], row["latest"])
        if row["sources"]:
            sources.update(row["sources"].split(","))
    index_sources = conn.execute("""
        SELECT source_batch_id FROM picker_daily_observation
        WHERE kind='INDEX' AND trade_date BETWEEN ? AND ? AND received_at <= ?
        UNION
        SELECT h.source_batch_id FROM index_daily_bar h JOIN source_batch b ON b.batch_id=h.source_batch_id
        WHERE h.trade_date BETWEEN ? AND ? AND julianday(b.received_at) <= julianday(?) AND b.status='SUCCESS'
    """, (start, end, as_of, start, end, as_of))
    sources.update(row["source_batch_id"] for row in index_sources)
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
    official_risks, risk_sources = load_exchange_risk(conn, cutoff)
    references, reference_sources = load_references(conn, cutoff)
    xt_states, xt_bands, xt_sources = load_equity_evidence(conn, cutoff)
    batch_ids.update(risk_sources | reference_sources | xt_sources)
    batch_ids.update(row["source_batch_id"] for row in identities.values() if row.get("source_batch_id"))
    calendar = conn.execute("""
        SELECT c.trade_date, c.source_batch_id FROM trading_calendar c
        LEFT JOIN source_batch b ON b.batch_id = c.source_batch_id
        WHERE c.trade_date <= ? AND c.is_trading_day = 1
          AND (c.source_batch_id IS NULL OR julianday(b.received_at) <= julianday(?))
          AND c.trade_date >= ?
        ORDER BY c.trade_date DESC
    """, (trade_date, cutoff.isoformat(), (local_day - timedelta(days=550)).isoformat())).fetchall()
    sessions = sorted(row["trade_date"] for row in calendar if row["trade_date"] < trade_date)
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
    history_ready = sum(
        bool(required := _needs_history(row, sessions)) and any(
            count >= required and latest == sessions[-1] for count, latest in counts.get(sid, {}).values()
        )
        for sid, row in identities.items()
    )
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
    batch_ids.update(row["source_batch_id"] for row in market["daily"] if row.get("source_batch_id"))
    market.update(quote=_last(market_points, cutoff), breadth=mean(breadth) if breadth else None,
                  quote_points=[market_points[key] for key in sorted(market_points)])
    quality = {"status": "BLOCKED" if reasons else "VALID", "reasons": sorted(reasons),
               "universe_size": len(identities), "expected_equities": expected,
               "fresh_quote_count": len(current_quotes), "daily_ready_count": history_ready,
               "minimum_daily_sessions": MINIMUM_DAILY_HISTORY, "minimum_coverage": MINIMUM_COVERAGE,
               **_context_coverage(identities, current_quotes, memberships, points["INDEX"], market,
                                   local_day, cutoff, official_risks, references, xt_states, xt_bands)}
    return {"decision_cutoff": cutoff.isoformat(), "mode": mode, "scope_id": explicit_scope,
            "universe_scope": explicit_scope, "quality": quality, "source_batch_ids": sorted(batch_ids),
            "market": market, "securities": SecurityInputs(conn, cutoff, identities, memberships, points, sessions,
                                         official_risks, references, xt_states, xt_bands)}
