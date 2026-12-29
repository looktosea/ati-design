"""Compact publications and fixed 30-calendar-day observation periods."""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

BEIJING = ZoneInfo("Asia/Shanghai")
STRATEGIES = {
    "TR": "趋势回调企稳，尾盘价格恢复",
    "BR": "突破整理区间，成交活跃度改善",
    "OR": "恐慌性超跌待核验，尾盘出现反弹确认",
    "DV": "价格与量能底背离，尾盘出现转强确认",
}
OBSERVATION_PERIOD = timedelta(days=30)
QUALITY_COUNTERS = (
    "count", "universe_size", "expected_equities", "fresh_quote_count",
    "daily_ready_count", "minimum_daily_sessions", "minimum_coverage",
    "trade_status_count", "limit_prices_count", "risk_review_count", "official_exchange_risk_count", "official_bse_limit_count",
    "industry_membership_count", "industry_quote_count",
    "benchmark_quote_count", "benchmark_daily_count",
)
VERSION_FIELDS = (
    "strategy_version", "policy_version", "factor_version", "parameter_hash",
    "data_snapshot_id", "market_state", "scope_id",
)


def _datetime(value):
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return parsed.replace(tzinfo=BEIJING) if parsed.tzinfo is None else parsed


def _timestamp(value):
    return _datetime(value).astimezone(timezone.utc).isoformat(timespec="microseconds")


def _strategy_rows(strategy_id, strategy, blocked):
    status = strategy.get("status")
    route = strategy.get("route")
    reason = strategy.get("reason")
    summary = {"reason": reason} if isinstance(reason, str) and reason else {}
    if blocked or status not in {None, "VALID", "DISABLED", "PAUSED", "OBSERVE", "NO_CANDIDATE"}:
        return {"status": "BLOCKED", "candidates": [], **summary}
    if route in {"PAUSED", "OBSERVE"} and status in {None, "VALID"}:
        status = route
    if status in {"DISABLED", "PAUSED", "OBSERVE", "NO_CANDIDATE"}:
        return {"status": status, "candidates": [], **summary}
    picks = {}
    for candidate in strategy.get("candidates", ()):
        security_id = candidate.get("security_id")
        if not security_id or security_id in picks or candidate.get("eligible") is False:
            continue
        reason = candidate.get("reason")
        picks[security_id] = {
            "security_id": security_id,
            "name": candidate.get("name"),
            "reason": reason.strip() if isinstance(reason, str) and reason.strip() else STRATEGIES[strategy_id],
            **{key: candidate[key] for key in VERSION_FIELDS
               if key in candidate},
        }
        if len(picks) == 3:
            break
    return {"status": "VALID" if picks else "NO_CANDIDATE",
            "candidates": list(picks.values()), **summary}


def save_run(conn, result, *, decision_cutoff, mode="LIVE", published_at=None):
    """Persist one immutable publication per mode and cutoff in one transaction."""
    if mode not in {"LIVE", "REPLAY"}:
        raise ValueError("mode must be LIVE or REPLAY")
    cutoff = _timestamp(decision_cutoff)
    timestamp = published_at if published_at is not None else (
        cutoff if mode == "REPLAY" else datetime.now(timezone.utc)
    )
    publication_day = _datetime(cutoff).astimezone(BEIJING).date().isoformat()
    publication_id = "rec-" + hashlib.sha256(f"{mode}:{cutoff}".encode()).hexdigest()[:24]
    quality = result.get("quality") or {}
    quality_status = quality.get("status") if isinstance(quality, dict) else quality
    quality_summary = {"status": quality_status} if quality_status else {}
    if isinstance(quality, dict):
        quality_summary.update({
            key: quality[key] for key in QUALITY_COUNTERS
            if isinstance(quality.get(key), (int, float)) and not isinstance(quality[key], bool)
        })
        for key in ("reasons", "context_reasons"):
            reasons = quality.get(key)
            if isinstance(reasons, (list, tuple)):
                quality_summary[key] = list(dict.fromkeys(item for item in reasons if isinstance(item, str)))
    blocked = (result.get("status") not in {None, "VALID", "NO_CANDIDATE"}
               or quality_status != "VALID")
    strategies = {
        key: _strategy_rows(key, (result.get("strategies") or {}).get(key, {"status": "BLOCKED"}), blocked)
        for key in STRATEGIES
    }
    candidates = {}
    for strategy_id, view in strategies.items():
        for row in view["candidates"]:
            entry = candidates.setdefault(row["security_id"], {**row, "strategy_ids": []})
            entry["strategy_ids"].append(strategy_id)
    all_blocked = all(view["status"] == "BLOCKED" for view in strategies.values())
    status = "BLOCKED" if blocked or all_blocked else "VALID" if candidates else "NO_CANDIDATE"
    payload = {
        "publication_id": publication_id,
        "decision_cutoff": cutoff,
        "published_at": _timestamp(timestamp),
        "trade_date": publication_day,
        "mode": mode,
        "status": status,
        "quality": quality_summary,
        "strategies": strategies,
        "candidates": list(candidates.values()),
        **{key: result[key] for key in VERSION_FIELDS if key in result},
    }
    if result.get("provenance_hash"):
        payload["provenance_hash"] = result["provenance_hash"]
    elif batches := result.get("source_batch_ids"):
        manifest = json.dumps(sorted(set(batches)), ensure_ascii=False, separators=(",", ":"))
        payload["provenance_hash"] = hashlib.sha256(manifest.encode()).hexdigest()
    # A savepoint supports both standalone calls and existing caller transactions.
    conn.execute("SAVEPOINT save_recommendation")
    try:
        insert = conn.execute(
            """INSERT INTO recommendation_run VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(mode, decision_cutoff) DO NOTHING""",
            (publication_id, mode, cutoff, publication_day, payload["published_at"], status,
             json.dumps(payload, ensure_ascii=False, allow_nan=False)),
        )
        if insert.rowcount:
            conn.executemany(
                "INSERT INTO recommendation_pick VALUES (?, ?, ?, ?, ?)",
                [(publication_id, strategy, rank, row["security_id"], row["name"])
                 for strategy, view in strategies.items()
                 for rank, row in enumerate(view["candidates"], 1)],
            )
        else:
            payload = json.loads(conn.execute(
                "SELECT payload_json FROM recommendation_run WHERE mode=? AND decision_cutoff=?",
                (mode, cutoff),
            ).fetchone()[0])
            if payload.get("scope_id", "ALL_A_SHARES") != result.get("scope_id", "ALL_A_SHARES"):
                raise ValueError(f"{mode} cutoff already published for another scope")
    except BaseException:
        conn.execute("ROLLBACK TO save_recommendation")
        raise
    finally:
        conn.execute("RELEASE save_recommendation")
    return payload


def _observation_rows(conn, day, cutoff):
    """Rebuild active intervals in event order, including late imported runs."""
    earliest = day - OBSERVATION_PERIOD + timedelta(days=1)
    history = conn.execute(
        """WITH recent_securities AS (
               SELECT DISTINCT pick.security_id
               FROM recommendation_run run
               JOIN recommendation_pick pick USING (publication_id)
               WHERE run.mode='LIVE' AND run.trade_date>=?
                 AND run.decision_cutoff<=? AND run.published_at<=?
           )
           SELECT pick.security_id, pick.name, pick.strategy_id, run.trade_date
           FROM recent_securities recent
           JOIN recommendation_pick pick USING (security_id)
           JOIN recommendation_run run USING (publication_id)
           WHERE run.mode='LIVE' AND run.decision_cutoff<=? AND run.published_at<=?
           ORDER BY run.decision_cutoff, pick.strategy_id, pick.security_id""",
        (earliest.isoformat(), cutoff, cutoff, cutoff, cutoff),
    )
    active = {}
    for security_id, name, strategy_id, raw_date in history:
        seen = date.fromisoformat(raw_date)
        row = active.get(security_id)
        if row is None or seen >= row["expires_on"]:
            row = {"security_id": security_id, "name": name, "strategy_ids": set(),
                   "first_seen": seen, "last_seen": seen, "expires_on": seen + OBSERVATION_PERIOD}
            active[security_id] = row
        if name:
            row["name"] = name
        row["strategy_ids"].add(strategy_id)
        row["last_seen"] = seen
    return [
        {**row, "strategy_ids": [key for key in STRATEGIES if key in row["strategy_ids"]],
         **{key: row[key].isoformat() for key in ("first_seen", "last_seen", "expires_on")}}
        for row in sorted(active.values(), key=lambda row: (-row["last_seen"].toordinal(), row["security_id"]))
        if day < row["expires_on"]
    ]


def dashboard_data(conn, as_of=None):
    """Fetch today's latest live publication and the active observation list."""
    if isinstance(as_of, date) and not isinstance(as_of, datetime):
        as_of = datetime.combine(as_of, time.max, BEIJING)
    elif isinstance(as_of, str) and len(as_of) == 10:
        as_of = datetime.combine(date.fromisoformat(as_of), time.max, BEIJING)
    moment = _datetime(as_of) if as_of is not None else datetime.now(BEIJING)
    day = moment.astimezone(BEIJING).date()
    timestamp = _timestamp(moment)
    response = {
        "cutoff": None,
        "status": "NO_RUN",
        "strategies": {key: {"status": "NO_RUN", "candidates": []} for key in STRATEGIES},
        "watchlist": [],
    }
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='recommendation_run'"
    ).fetchone()
    if not exists:
        return response
    run = conn.execute(
        """SELECT payload_json FROM recommendation_run
           WHERE mode='LIVE' AND trade_date=? AND decision_cutoff<=? AND published_at<=?
           ORDER BY decision_cutoff DESC LIMIT 1""",
        (day.isoformat(), timestamp, timestamp),
    ).fetchone()
    if run:
        payload = json.loads(run[0])
        response.update(cutoff=payload["decision_cutoff"], status=payload["status"],
                        strategies=payload["strategies"])
    response["watchlist"] = _observation_rows(conn, day, timestamp)
    return response
